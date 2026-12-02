"""The Windows test gate: a project's pytest suite run on a Windows host, reading the share.

Contents:
    * ``settings`` - bmk's ``[windows]`` configuration section, validated at the boundary.
    * ``gate`` - when the gate runs, what it asks the host to do, and its verdict.
    * ``ssh_runner`` - the real transport: copy ``agent.ps1`` over scp and run it over ssh.
"""
