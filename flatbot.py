#!/usr/bin/env python3
"""Berlin rental bot entry point.

The bot code lives in the `wbsbot` package (small modules, one area each).
This file only calls `wbsbot.cli.main()`, so workflows, probes and tests keep
working with `python flatbot.py ...`.
"""
from wbsbot.cli import main

if __name__ == "__main__":
    main()
