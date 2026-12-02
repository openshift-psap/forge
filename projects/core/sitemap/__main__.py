"""
Regenerate the checked-in type registry:

    python -m projects.core.sitemap > projects/core/sitemap/sitemap_types.yaml
"""

import sys

import yaml

from projects.core.sitemap.types import registry_data


def main():
    yaml.safe_dump(registry_data(), sys.stdout, sort_keys=False)


if __name__ == "__main__":
    main()
