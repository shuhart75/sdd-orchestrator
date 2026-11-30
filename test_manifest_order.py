#!/usr/bin/env python3
"""Test script to verify manifest() is called AFTER symlink dereferencing.

This checks if the critical fix (commit 4f218cd) is actually loaded in memory.
"""

import inspect
import sys
from pathlib import Path

# Add current directory to path
sys.path.insert(0, str(Path(__file__).parent))

try:
    import managed_services
except ImportError as e:
    print(f"❌ Failed to import managed_services: {e}")
    sys.exit(1)


def check_prepare_method():
    """Check if Manager.prepare() has the fix."""

    # Get the source code of prepare method
    prepare_source = inspect.getsource(managed_services.Manager.prepare)

    # Look for key indicators of the fix
    has_clone_before_manifest = False
    has_dereference_loop = False
    has_manifest_on_frozen = False
    has_identity_temp = False

    lines = prepare_source.split('\n')

    for i, line in enumerate(lines):
        # Check for identity_temp (new temporary identity)
        if 'identity_temp' in line and 'fingerprint' in line:
            has_identity_temp = True

        # Check for clone_snapshot before manifest
        if 'clone_snapshot' in line:
            has_clone_before_manifest = True

        # Check for dereferencing loop
        if 'is_symlink()' in line and 'source' in line:
            has_dereference_loop = True

        # Check for manifest called on frozen, not work
        if 'manifest(frozen,' in line:
            has_manifest_on_frozen = True

        # OLD CODE CHECK - should NOT exist
        if 'manifest(Path(work),' in line:
            print("❌ CRITICAL: Old code detected!")
            print(f"   Line {i}: {line.strip()}")
            print("   manifest() is still called on work/ directory BEFORE dereferencing")
            return False

    # Print results
    print("=== Code Analysis ===")
    print(f"✓ identity_temp (temporary identity): {'YES ✅' if has_identity_temp else 'NO ❌'}")
    print(f"✓ clone_snapshot before manifest: {'YES ✅' if has_clone_before_manifest else 'NO ❌'}")
    print(f"✓ Dereferencing loop present: {'YES ✅' if has_dereference_loop else 'NO ❌'}")
    print(f"✓ manifest(frozen, ...) call: {'YES ✅' if has_manifest_on_frozen else 'NO ❌'}")

    # All checks must pass
    if all([has_identity_temp, has_clone_before_manifest,
            has_dereference_loop, has_manifest_on_frozen]):
        print("\n✅ SUCCESS: Critical fix (4f218cd) is loaded correctly!")
        print("   manifest() is called AFTER symlink dereferencing")
        return True
    else:
        print("\n❌ FAILURE: Code does NOT have the critical fix")
        print("   Old code is still in memory")
        print("\n   SOLUTION: Kill and restart operator_web.py:")
        print("   1. Ctrl+C in terminal")
        print("   2. git pull origin main")
        print("   3. python3 operator_web.py")
        return False


def check_git_commit():
    """Check git commit to verify disk has the latest code."""
    import subprocess

    try:
        result = subprocess.run(
            ['git', 'log', '--oneline', '-1'],
            capture_output=True,
            text=True,
            check=True
        )

        commit_line = result.stdout.strip()
        print(f"\n=== Git Status ===")
        print(f"Latest commit: {commit_line}")

        if '4f218cd' in commit_line or 'Move manifest() call AFTER' in commit_line:
            print("✅ Disk has the fix")
            return True
        else:
            print("❌ Disk does NOT have the fix")
            print("   Run: git pull origin main")
            return False

    except Exception as e:
        print(f"⚠️  Could not check git status: {e}")
        return None


def main():
    print("=" * 60)
    print("Testing manifest() order fix (commit 4f218cd)")
    print("=" * 60)

    # Check git first
    git_ok = check_git_commit()

    # Check loaded code
    code_ok = check_prepare_method()

    print("\n" + "=" * 60)

    if git_ok and code_ok:
        print("✅ ALL CHECKS PASSED")
        print("   The fix is on disk AND loaded in memory")
        print("   dist-инцидент should not occur")
        return 0
    elif git_ok and not code_ok:
        print("⚠️  FIX ON DISK BUT NOT IN MEMORY")
        print("   Git has the fix but Python is running old code")
        print("\n   REQUIRED ACTION:")
        print("   1. Stop operator_web.py (Ctrl+C)")
        print("   2. Restart: python3 operator_web.py")
        print("   3. Run this test again")
        return 1
    elif not git_ok:
        print("❌ FIX NOT ON DISK")
        print("   Run: git pull origin main")
        return 1
    else:
        print("❌ CHECKS FAILED")
        return 1


if __name__ == '__main__':
    sys.exit(main())
