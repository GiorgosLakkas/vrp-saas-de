"""Ensures the project root is importable as `app` when running pytest
from any working directory."""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
