# src/build.py
#!/usr/bin/env python
"""Build script for Vercel deployment"""
import os
import shutil
import subprocess
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent


def run_command(cmd, cwd=None):
    """Exécute une commande shell et affiche la sortie"""
    print(f"Running: {' '.join(cmd) if isinstance(cmd, list) else cmd}")
    result = subprocess.run(
        cmd if isinstance(cmd, list) else cmd.split(),
        cwd=cwd,
        capture_output=True,
        text=True,
    )
    if result.stdout:
        print(result.stdout)
    if result.stderr:
        print(result.stderr, file=sys.stderr)
    if result.returncode != 0:
        raise RuntimeError(f"Command failed: {cmd}")


def main():
    # 1. Compiler Tailwind CSS si npm & node_modules sont disponibles (sinon utiliser styles.css pré-compilé)
    tailwind_src = BASE_DIR / "theme" / "static_src"
    compiled_css = BASE_DIR / "static" / "css" / "dist" / "styles.css"
    npm_bin = shutil.which("npm")
    if (tailwind_src / "package.json").exists() and npm_bin:
        try:
            if not (tailwind_src / "node_modules").exists():
                print("Installing Tailwind dependencies...")
                run_command([npm_bin, "install", "--no-audit", "--no-fund"], cwd=tailwind_src)
            print("Compiling Tailwind CSS...")
            run_command([npm_bin, "run", "build"], cwd=tailwind_src)
        except Exception as exc:
            if compiled_css.exists():
                print(f"Tailwind build skipped ({exc}); using committed pre-compiled styles.css.")
            else:
                raise
    elif compiled_css.exists():
        print("Using committed pre-compiled styles.css.")

    # 2. Collecter les fichiers statiques Django
    print("Collecting static files...")
    run_command([sys.executable, "manage.py", "collectstatic", "--noinput"], cwd=BASE_DIR)

    print("Build completed successfully!")


if __name__ == "__main__":
    main()
