"""Bounded subprocess launcher for real mutation CLI fixtures."""
import subprocess


def run_mutation_cli(args, *, timeout, **kwargs):
    return subprocess.run(args, timeout=timeout, **kwargs)
