"""Devolve ao sistema a memória que sobrou depois de uma busca grande.

A Discloud mata o bot quando ele passa do limite de RAM do discloud.config. O Python libera os
objetos, mas o malloc do Linux (glibc) costuma segurar as páginas: depois de ler um feed de 4 MB
o processo continua "gordo" e cada busca empurra o consumo um pouco mais para cima.
malloc_trim(0) devolve essas páginas. Fora do Linux, só roda o coletor de lixo.
"""

import ctypes
import gc
import sys

try:
    _malloc_trim = ctypes.CDLL("libc.so.6").malloc_trim if sys.platform.startswith("linux") else None
except (OSError, AttributeError):
    _malloc_trim = None


def liberar():
    gc.collect()
    if _malloc_trim is not None:
        _malloc_trim(0)


def uso_mb():
    """RSS atual em MB (só Linux; None nos outros sistemas)."""
    try:
        with open("/proc/self/status") as f:
            for linha in f:
                if linha.startswith("VmRSS:"):
                    return int(linha.split()[1]) // 1024
    except OSError:
        pass
    return None
