"""Clear Git's repository-locating variables before any test runs.

A Git hook (pre-commit runs this suite) exports GIT_DIR, GIT_INDEX_FILE and friends.
Inherited by fixtures, every `git init/commit/push` would act on this repository
instead of the sandbox: on 2026-12-22 that turned the main checkout bare.
"""
import os

# `git rev-parse --local-env-vars`, fixed here so clearing never depends on running git.
GIT_LOCAL_ENV = ('GIT_ALTERNATE_OBJECT_DIRECTORIES', 'GIT_CONFIG', 'GIT_CONFIG_PARAMETERS', 'GIT_CONFIG_COUNT',
                 'GIT_OBJECT_DIRECTORY', 'GIT_DIR', 'GIT_WORK_TREE', 'GIT_IMPLICIT_WORK_TREE', 'GIT_GRAFT_FILE',
                 'GIT_INDEX_FILE', 'GIT_NO_REPLACE_OBJECTS', 'GIT_REPLACE_REF_BASE', 'GIT_PREFIX',
                 'GIT_INTERNAL_SUPER_PREFIX', 'GIT_SHALLOW_FILE', 'GIT_COMMON_DIR')
for _name in GIT_LOCAL_ENV:
    os.environ.pop(_name, None)
