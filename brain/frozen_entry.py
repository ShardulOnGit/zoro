"""PyInstaller entry point for the frozen Zoro brain.

`zoro_brain/__main__.py` uses relative imports, which break when PyInstaller
analyzes it as a top-level script. This wrapper imports the package the normal
way so the bundle behaves exactly like `python -m zoro_brain`.
"""

import sys

from zoro_brain.__main__ import main

if __name__ == "__main__":
    sys.exit(main())
