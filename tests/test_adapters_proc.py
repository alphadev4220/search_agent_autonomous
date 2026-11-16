"""The C adapters' process checks cannot match the shell that carries them (the pgrep -f self-match: on 11-16 the
confirm_c reconcile 'found' a run that was never launched, because the pattern was in the ssh command line itself)."""
import re

from sa_auto.adapters.ctest import proc_pattern


def test_proc_pattern_matches_the_process_not_its_own_shell():
    name = 'sa_au_XCALe7a95976'
    pat = proc_pattern(name) + ' '
    real = f'/mnt/work/venv/bin/python -B /mnt/work/minos_worktree/inv_c/h/sa_search.py /x/data/au_e7a95976_live {name} 0.5 4'
    shell = f'bash -c test -f /x/out/{name}.txt && echo OUT; pgrep -f "{pat}" >/dev/null && echo PROC; true'
    assert re.search(pat, real) and not re.search(pat, shell)
