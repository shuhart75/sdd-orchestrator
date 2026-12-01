"""Bounded, workspace-local artifact copies using only the standard library."""
from pathlib import Path
import shutil
import uuid


def check_tree(source, root, ancestors=()):
    root = Path(root).resolve()
    source = Path(source)
    resolved = source.resolve(strict=True)
    if not resolved.is_relative_to(root):
        raise ValueError('Artifact link escapes workspace: ' + str(source))
    if resolved in ancestors:
        raise ValueError('Cyclic artifact link: ' + str(source))
    if resolved.is_dir():
        for item in resolved.iterdir():
            check_tree(item, root, (*ancestors, resolved))
    elif not resolved.is_file():
        raise ValueError('Artifact must contain regular files: ' + str(source))


def materialize(source, destination, root):
    """Validate the entire source before replacing a destination, including links."""
    source, destination = Path(source), Path(destination)
    check_tree(source, root)
    temporary = destination.with_name(destination.name + '.copy-' + uuid.uuid4().hex)
    try:
        if source.is_dir():
            shutil.copytree(source, temporary, symlinks=False)
        else:
            temporary.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, temporary)
        if destination.is_symlink() or destination.is_file():
            destination.unlink()
        elif destination.exists():
            shutil.rmtree(destination)
        temporary.replace(destination)
    finally:
        if temporary.is_dir():
            shutil.rmtree(temporary)
        elif temporary.exists():
            temporary.unlink()
