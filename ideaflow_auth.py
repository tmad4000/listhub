"""First-party OIDC login with explicit linking to existing ListHub accounts."""
import base64
import hashlib
import json
import os
import secrets
import time
import urllib.parse
import urllib.request

from cryptography.fernet import Fernet
import jwt
from flask import has_request_context, abort, g, jsonify, Blueprint, current_app, flash, redirect, render_template, request, session, url_for
from flask_login import current_user, login_user, logout_user
from nanoid import generate
from db import get_db
from models import User

ideaflow_bp = Blueprint('ideaflow', __name__)
ISSUER = os.environ.get('LISTHUB_IDEAFLOW_ISSUER', 'https://id.ideaflow.app/api/auth')


def _hash(value):
    return hashlib.sha256(value.encode()).hexdigest()

def _marker(key):
    return _hash('ListHub logout:'+key)

def _cipher(key):
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(('ListHub binding:'+key).encode()).digest()))

def _save_binding(user, tokens, name):
    receipt=tokens.get('ideaflow_session_receipt')
    if not isinstance(receipt,str) or len(receipt)!=43 or not all(c.isascii() and (c.isalnum() or c in '-_') for c in receipt):
        return None
    key=secrets.token_urlsafe(32)
    sealed=_cipher(key).encrypt(json.dumps({'receipt':receipt,'hint':tokens['id_token'],'name':name}).encode()).decode()
    db=get_db()
    db.execute('INSERT INTO issuer_browser_sessions(key_hash,user_id,binding,expires_at) VALUES(?,?,?,?)',(_hash(key),user.id,sealed,int(time.time())+604800))
    db.commit()
    return key

def _binding(key):
    if not key or not current_user.is_authenticated:
        return None
    row=get_db().execute('SELECT binding FROM issuer_browser_sessions WHERE key_hash=? AND user_id=? AND expires_at>?',(_hash(key),current_user.id,int(time.time()))).fetchone()
    return json.loads(_cipher(key).decrypt(row[0].encode())) if row else None

def _forget(key):
    if key:
        db=get_db()
        db.execute('DELETE FROM issuer_browser_sessions WHERE key_hash=?',(_hash(key),))
        db.commit()

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,*args):
        return None

def _provider_request(url,body=None):
    req=urllib.request.Request(url,data=json.dumps(body).encode() if body else None,headers={'Content-Type':'application/json'})
    try:
        with urllib.request.build_opener(_NoRedirect()).open(req,timeout=4) as response:
            return response.read()
    except (OSError,ValueError):
        abort(503)

def _active(cfg,receipt):
    data=json.loads(_provider_request(ISSUER+'/oauth2/session-status',{'client_id':cfg['client_id'],'receipt':receipt}))
    if not isinstance(data.get('active'),bool):
        abort(503)
    return data['active']

@ideaflow_bp.before_app_request
def check_browser_session():
    if os.environ.get('IDEAFLOW_AUTO_SIGNIN')!='1' or request.endpoint in ('static','ideaflow.callback','ideaflow.login','ideaflow.switch_account'):
        return
    key=session.get('issuer_browser_key')
    if current_user.is_authenticated:
        g.issuer_binding=_binding(key)
        if (key and (not g.issuer_binding or not _active(config(),g.issuer_binding['receipt']))) or (not key and os.environ.get('IDEAFLOW_REQUIRE_SESSION_STATUS')=='1'):
            _forget(key)
            session.clear()
            logout_user()
            g.issuer_binding=None
    if not current_user.is_authenticated and request.path in ('/','/explore') and request.method=='GET' and request.headers.get('Sec-Fetch-Dest')=='document' and request.args.get('signin')!='guest' and not session.get('ideaflow_signed_out'):
        return start(silent=True,landing=request.path)
    if request.endpoint=='auth.logout' and current_user.is_authenticated:
        return render_template('issuer_logout.html')

@ideaflow_bp.app_context_processor
def browser_menu():
    key=session.get('issuer_browser_key')
    return {'issuer_logout_marker':_marker(key) if key else None}

@ideaflow_bp.get('/auth/ideaflow/session')
def browser_identity():
    key=session.get('issuer_browser_key')
    return jsonify(username=current_user.username if current_user.is_authenticated else None,name=(getattr(g,'issuer_binding',None) or {}).get('name'),logoutMarker=_marker(key) if key and current_user.is_authenticated else None)

@ideaflow_bp.post('/auth/ideaflow/logout')
def browser_logout():
    cfg=config()
    if not cfg:
        abort(404)
    cb=urllib.parse.urlsplit(cfg['redirect_uris'][0])
    if request.headers.get('Origin')!=cb.scheme+'://'+cb.netloc:
        abort(403)
    key=session.get('issuer_browser_key')
    local=request.form.get('scope')=='local'
    if key:
        if not secrets.compare_digest(request.form.get('session',''),_marker(key)):
            abort(409)
        binding=_binding(key)
        if binding and not local:
            metadata=json.loads(_provider_request(ISSUER+'/.well-known/openid-configuration'))
            endpoint=metadata.get('end_session_endpoint','')
            parsed=urllib.parse.urlsplit(endpoint)
            if parsed.scheme!='https' or parsed.netloc!=urllib.parse.urlsplit(ISSUER).netloc:
                abort(503)
            _provider_request(endpoint+'?'+urllib.parse.urlencode({'client_id':cfg['client_id'],'id_token_hint':binding['hint']}))
            if _active(cfg,binding['receipt']):
                abort(502)
        _forget(key)
    session.clear()
    logout_user()
    if local:
        session['ideaflow_signed_out']=True
    return redirect('/?signin=guest',303)

def config():
    path = os.environ.get('LISTHUB_IDEAFLOW_CONFIG')
    if not path:
        return None
    with open(path) as source:
        cfg = json.load(source)
    if cfg.get('issuer') != ISSUER or not cfg.get('client_id') or not cfg.get('client_secret'):
        raise RuntimeError('Invalid ListHub Ideaflow client configuration')
    return cfg


def local_next(value):
    return value if value and value.startswith('/') and not value.startswith('//') and '\\' not in value and not any(ord(c) < 32 for c in value) else '/dash'


def enabled():
    return config() is not None


def start(silent=False, choose=False,landing=None):
    cfg = config()
    if not cfg:
        return redirect(url_for('auth.noos_login'))
    state, nonce, verifier = (secrets.token_urlsafe(32) for _ in range(3))
    next_path = local_next(landing or request.args.get('next'))
    session['ideaflow_pending'] = dict(state=state, nonce=nonce, verifier=verifier, created=time.time(), next=next_path, silent=silent)
    params = dict(client_id=cfg['client_id'], redirect_uri=cfg['redirect_uris'][0], response_type='code', scope='openid email profile', state=state, nonce=nonce, code_challenge=base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip('='), code_challenge_method='S256')
    if choose or (session.get('ideaflow_signed_out') and not silent):
        params['prompt'] = 'select_account'
    elif silent:
        params['prompt'] = 'none'
    return redirect(ISSUER + '/oauth2/authorize?' + urllib.parse.urlencode(params))


@ideaflow_bp.route('/auth/ideaflow/login')
def login():
    return start(silent=request.args.get('silent')=='1')


@ideaflow_bp.route('/auth/ideaflow/switch-account')
def switch_account():
    from auth import invalidate_pending_auth
    invalidate_pending_auth()
    logout_user()
    session['ideaflow_signed_out'] = True
    return start(choose=True)


def exchange(code, pending, cfg):
    body = urllib.parse.urlencode(dict(grant_type='authorization_code', code=code, redirect_uri=cfg['redirect_uris'][0], code_verifier=pending['verifier'], client_id=cfg['client_id'], client_secret=cfg['client_secret'])).encode()
    req = urllib.request.Request(ISSUER + '/oauth2/token', data=body, headers={'Content-Type': 'application/x-www-form-urlencoded'}, method='POST')
    with urllib.request.urlopen(req, timeout=12) as response:
        tokens = json.load(response)
    signing = jwt.PyJWKClient(ISSUER + '/jwks', timeout=12).get_signing_key_from_jwt(tokens['id_token'])
    claims = jwt.decode(tokens['id_token'], signing.key, algorithms=['EdDSA'], audience=cfg['client_id'], issuer=ISSUER, options={'require': ['exp', 'iat', 'iss', 'aud', 'sub', 'nonce']})
    if not secrets.compare_digest(claims['nonce'], pending['nonce']):
        raise ValueError('Nonce mismatch')
    if not isinstance(claims['sub'], str) or not claims['sub']:
        raise ValueError('Missing subject')
    if isinstance(claims['aud'], list) and len(claims['aud']) > 1 and claims.get('azp') != cfg['client_id']:
        raise ValueError('Authorized party mismatch')
    if has_request_context():
        g.issuer_tokens=tokens
    return claims


def resolve_user(claims):
    db = get_db()
    db.execute('BEGIN IMMEDIATE')
    try:
        mapping = db.execute('SELECT user_id FROM ideaflow_identity WHERE issuer=? AND subject=?', (ISSUER, claims['sub'])).fetchone()
        if mapping:
            user = User.get(db, mapping['user_id'])
            if not user:
                raise ValueError('Identity account unavailable')
            db.commit()
            return user
        email = claims.get('email', '')
        if claims.get('email_verified') is not True or not isinstance(email, str) or not email:
            raise ValueError('Verified email required')
        matches = db.execute('SELECT * FROM user WHERE lower(email)=lower(?)', (email,)).fetchall()
        if len(matches) > 1:
            raise ValueError('Account match requires support')
        if matches:
            # Never attach an identity to an existing legacy account on email alone.
            raise ValueError('Existing ListHub account requires explicit linking. Sign in with Noos or your local password first, then connect Ideaflow from your account menu.')
        username = ''.join(c for c in email.split('@')[0].lower() if c.isalnum())[:20] or 'user'
        base, suffix = username, 1
        while User.get_by_username(db, username):
            username, suffix = base + str(suffix), suffix + 1
        user_id = generate()
        db.execute('INSERT INTO user (id,username,display_name,email,password_hash) VALUES (?,?,?,?,?)', (user_id, username, claims.get('name') or username, email.lower(), '!ideaflow-oidc'))
        db.execute('INSERT INTO ideaflow_identity (issuer,subject,user_id) VALUES (?,?,?)', (ISSUER, claims['sub'], user_id))
        db.commit()
        try:
            from git_backend import init_user_repo
            init_user_repo(username)
        except Exception:
            current_app.logger.warning('New account git repo initialization deferred')
        return User.get(db, user_id)
    except Exception:
        db.rollback()
        raise


@ideaflow_bp.route('/auth/ideaflow/link', methods=['POST'])
def link():
    if not current_user.is_authenticated:
        return redirect(url_for('auth.login_local'))
    response = start(choose=True)
    session['ideaflow_pending']['link_user_id'] = current_user.id
    session.modified = True
    return response


def login_fallback(pending=None):
    return redirect(url_for('auth.login', auto='off', next=local_next((pending or {}).get('next'))))


@ideaflow_bp.route('/auth/ideaflow/callback')
def callback():
    pending = session.pop('ideaflow_pending', None)
    if not pending or time.time() - pending['created'] > 300 or not request.args.get('state') or not secrets.compare_digest(request.args['state'], pending['state']):
        flash('Sign-in expired. Please try again.', 'error')
        return login_fallback(pending)
    if request.args.get('error'):
        if pending['silent']:
            if pending['next'] in ('/','/explore'):
                return redirect(pending['next']+'?signin=guest')
            session['ideaflow_auto_attempted'] = True
        else:
            flash('Sign-in was cancelled or unavailable.', 'error')
        return login_fallback(pending)
    try:
        claims = exchange(request.args['code'], pending, config())
        if pending.get('link_user_id'):
            if not current_user.is_authenticated or current_user.id != pending['link_user_id']:
                raise ValueError('Sign in to the original ListHub account again before linking')
            db = get_db()
            db.execute('BEGIN IMMEDIATE')
            try:
                existing = db.execute('SELECT user_id FROM ideaflow_identity WHERE issuer=? AND subject=?', (ISSUER, claims['sub'])).fetchone()
                local = db.execute('SELECT subject FROM ideaflow_identity WHERE issuer=? AND user_id=?', (ISSUER, current_user.id)).fetchone()
                if (existing and existing['user_id'] != current_user.id) or (local and local['subject'] != claims['sub']):
                    raise ValueError('This account is already connected to another identity')
                db.execute('INSERT OR IGNORE INTO ideaflow_identity (issuer,subject,user_id) VALUES (?,?,?)', (ISSUER, claims['sub'], current_user.id))
                db.commit()
            except Exception:
                db.rollback()
                raise
            user = current_user
        else:
            user = resolve_user(claims)
        key=_save_binding(user,getattr(g,'issuer_tokens',{}),claims.get('name'))
        if not key and os.environ.get('IDEAFLOW_REQUIRE_SESSION_STATUS')=='1':
            abort(503)
        _forget(session.pop('issuer_browser_key',None))
        if key:
            session['issuer_browser_key']=key
        login_user(user, remember=not bool(key))
        session.pop('ideaflow_signed_out', None)
        session.pop('ideaflow_auto_attempted', None)
        return redirect(pending['next'])
    except ValueError as error:
        flash(str(error), 'error')
    except Exception:
        flash('Ideaflow sign-in could not finish. Please try again.', 'error')
    return login_fallback(pending)
