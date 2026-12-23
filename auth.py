"""Optional app password, and a refusal to run exposed without one.

This is a basic safeguard, not a replacement for an authenticating proxy.
"""
import hmac
import os
import sys
import threading
import time

LOOPBACK = {'127.0.0.1', 'localhost', '::1', '[::1]'}
MAX_FAILURES = 5
LOCK_SECONDS = 60


def startup_problem(bind_address, env=None):
    """Return why the app must not start, or None."""
    env = os.environ if env is None else env
    if env.get('APP_PASSWORD'):
        return None
    if env.get('TUNNEL_CONFIGURED'):
        return ('Refusing to start: a Cloudflare tunnel token is configured, which exposes the app, '
                'but APP_PASSWORD is not set. Set APP_PASSWORD in .env or remove CLOUDFLARE_TUNNEL_TOKEN.')
    if (bind_address or '').strip() not in LOOPBACK:
        return (f'Refusing to start: the app is configured to listen on "{bind_address or "all interfaces"}", '
                'not only localhost, and APP_PASSWORD is not set. Set APP_PASSWORD in .env, '
                'or set BIND_ADDRESS=127.0.0.1.')
    return None


class LoginGuard:
    """Constant-time password check with a lockout shared by all visitors."""

    def __init__(self, clock=time.monotonic, sleep=time.sleep):
        self._clock, self._sleep = clock, sleep
        self._lock = threading.Lock()
        self._failures = 0
        self._locked_until = 0.0

    def check(self, supplied, expected):
        with self._lock:  # also makes parallel guesses wait for each other
            if self._clock() < self._locked_until:
                return 'locked'
            if expected and hmac.compare_digest(supplied.encode('utf-8'), expected.encode('utf-8')):
                self._failures = 0
                return 'ok'
            self._failures += 1
            if self._failures >= MAX_FAILURES:
                self._failures = 0
                self._locked_until = self._clock() + LOCK_SECONDS
            self._sleep(1)
            return 'wrong'


def require_login(st):
    """Stop the Streamlit script unless this session may use the app."""
    bind = os.getenv('APP_BIND_ADDRESS') or st.get_option('server.address')
    problem = startup_problem(bind)
    if problem:
        st.error(problem)
        st.stop()
    expected = os.getenv('APP_PASSWORD')
    if not expected or st.session_state.get('authenticated'):
        return

    @st.cache_resource
    def guard():
        return LoginGuard()

    with st.form('login', clear_on_submit=True):
        supplied = st.text_input('App password', type='password')
        submitted = st.form_submit_button('Sign in')
    if submitted:
        result = guard().check(supplied, expected)
        if result == 'ok':
            st.session_state.authenticated = True
            st.rerun()
        elif result == 'locked':
            st.error(f'Too many wrong attempts. Wait {LOCK_SECONDS} seconds.')
        else:
            st.error('Wrong password.')
    st.stop()


if __name__ == '__main__':  # pre-start check used by docker-compose.yml
    message = startup_problem(os.getenv('APP_BIND_ADDRESS'))
    if message:
        sys.exit(message)
