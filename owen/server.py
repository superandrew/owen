import os
from .registry import Model

class ServerError(ValueError):
    pass

def build_command(m: Model) -> tuple[list[str], dict[str, str]]:
    """Build command and environment for a model backend."""
    env = dict(m.env)
    if m.backend == 'ollama':
        cmd = ['ollama', 'serve']
        env['OLLAMA_HOST'] = f'{m.host}:{m.port}'
        env['OLLAMA_CONTEXT_LENGTH'] = str(m.ctx)
    elif m.backend == 'llama':
        cmd = ['llama-server', '-m', m.model, '-c', str(m.ctx), '--host', m.host, '--port', str(m.port), '--jinja']
        cmd.extend(m.args)
    elif m.backend == 'mlx':
        cmd = ['mlx_lm.server', '--model', m.model, '--host', m.host, '--port', str(m.port)]
        cmd.extend(m.args)
    elif m.backend == 'splash':
        cmd = ['splash', 'serve', '--model', m.model, '--host', m.host, '--port', str(m.port), '--max-context', str(m.ctx)]
        cmd.extend((os.path.expanduser(a) for a in m.args))
    else:
        raise ServerError(f'unknown backend: {m.backend}')
    return (cmd, env)
