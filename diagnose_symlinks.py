#!/usr/bin/env python3
"""Diagnostic script to find symlinked dist/ artifacts in SDD runs.

Usage on macOS:
    python3 diagnose_symlinks.py

This will scan managed-services and workspaces for symlinked artifacts.
"""

import json
import os
import sys
from pathlib import Path
from datetime import datetime


def find_runs_dir():
    """Find GigaCode SDD runs directory on macOS."""
    candidates = [
        Path.home() / 'Library' / 'Application Support' / 'GigaCode SDD' / 'runs',
        Path.home() / '.local' / 'share' / 'gigacode-sdd' / 'runs',
        Path('/Users') / 'Shared' / 'GigaCode SDD' / 'runs',
    ]

    for path in candidates:
        if path.exists():
            return path

    return None


def check_symlinks(root_path):
    """Check for symlinks in service artifacts."""
    results = {
        'timestamp': datetime.now().isoformat(),
        'runs_dir': str(root_path),
        'findings': [],
        'summary': {}
    }

    # Find all service.json files
    service_files = list(root_path.glob('*/managed-services/*/service.json'))

    print(f"Found {len(service_files)} service definitions")

    symlink_count = 0
    broken_count = 0
    real_count = 0

    for service_file in service_files:
        try:
            with open(service_file) as f:
                service_data = json.load(f)

            workspace = Path(service_data.get('workspace', ''))
            if not workspace.exists():
                continue

            spec = service_data.get('spec', {})
            artifacts = spec.get('artifacts', [])
            service_id = spec.get('id', 'unknown')

            for artifact_name in artifacts:
                artifact_path = workspace / artifact_name

                if not artifact_path.exists():
                    finding = {
                        'type': 'missing',
                        'service': service_id,
                        'artifact': artifact_name,
                        'path': str(artifact_path),
                        'workspace': str(workspace)
                    }
                    results['findings'].append(finding)
                    continue

                if artifact_path.is_symlink():
                    try:
                        resolved = artifact_path.resolve()
                        is_broken = not resolved.exists()

                        finding = {
                            'type': 'symlink' if not is_broken else 'broken_symlink',
                            'service': service_id,
                            'artifact': artifact_name,
                            'path': str(artifact_path),
                            'target': str(resolved) if not is_broken else 'broken',
                            'workspace': str(workspace),
                            'inside_workspace': str(resolved).startswith(str(workspace.resolve())) if not is_broken else False
                        }
                        results['findings'].append(finding)

                        if is_broken:
                            broken_count += 1
                        else:
                            symlink_count += 1

                        print(f"⚠️  SYMLINK: {service_id}/{artifact_name}")
                        print(f"    Path: {artifact_path}")
                        print(f"    -> {resolved if not is_broken else 'BROKEN'}")

                    except Exception as e:
                        finding = {
                            'type': 'error',
                            'service': service_id,
                            'artifact': artifact_name,
                            'path': str(artifact_path),
                            'error': str(e)
                        }
                        results['findings'].append(finding)
                else:
                    real_count += 1

                    # Check for symlinks inside directory
                    if artifact_path.is_dir():
                        symlinks_inside = []
                        for item in artifact_path.rglob('*'):
                            if item.is_symlink():
                                symlinks_inside.append(str(item.relative_to(artifact_path)))

                        if symlinks_inside:
                            finding = {
                                'type': 'contains_symlinks',
                                'service': service_id,
                                'artifact': artifact_name,
                                'path': str(artifact_path),
                                'symlinks': symlinks_inside[:10]  # first 10
                            }
                            results['findings'].append(finding)
                            print(f"⚠️  CONTAINS SYMLINKS: {service_id}/{artifact_name}")
                            print(f"    Found {len(symlinks_inside)} symlinks inside")
                            if symlinks_inside:
                                print(f"    Examples: {', '.join(symlinks_inside[:3])}")

        except Exception as e:
            print(f"Error processing {service_file}: {e}")

    results['summary'] = {
        'total_services': len(service_files),
        'symlink_artifacts': symlink_count,
        'broken_symlinks': broken_count,
        'real_artifacts': real_count,
        'total_findings': len(results['findings'])
    }

    return results


def main():
    print("=== SDD Symlink Diagnostics (macOS) ===\n")

    runs_dir = find_runs_dir()
    if not runs_dir:
        print("❌ Could not find GigaCode SDD runs directory")
        print("Expected locations:")
        print("  - ~/Library/Application Support/GigaCode SDD/runs")
        print("  - ~/.local/share/gigacode-sdd/runs")
        return 1

    print(f"✓ Found runs directory: {runs_dir}\n")

    results = check_symlinks(runs_dir)

    print("\n=== SUMMARY ===")
    print(f"Total services checked: {results['summary']['total_services']}")
    print(f"Symlinked artifacts: {results['summary']['symlink_artifacts']}")
    print(f"Broken symlinks: {results['summary']['broken_symlinks']}")
    print(f"Real artifacts: {results['summary']['real_artifacts']}")
    print(f"Total findings: {results['summary']['total_findings']}")

    # Save detailed report
    report_file = Path.home() / 'sdd-symlink-report.json'
    with open(report_file, 'w') as f:
        json.dump(results, f, indent=2)

    print(f"\n✓ Detailed report saved to: {report_file}")

    if results['summary']['symlink_artifacts'] > 0 or results['summary']['broken_symlinks'] > 0:
        print("\n⚠️  ACTION REQUIRED: Symlinked artifacts found!")
        print("Solution: Restart orchestrator with latest code (commit f0af438)")
        print("The new code will automatically dereference symlinks during service preparation.")
        return 1

    return 0


if __name__ == '__main__':
    sys.exit(main())
