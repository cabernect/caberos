"""Desktop control substrate (v0.2.10/W7).

Accessibility-first computer use: mediated ``computer_*`` tools talk to a
single :class:`DesktopRegistry`, which enforces run-bound single-owner
control, observation-scoped element references and serialized access to a
:class:`DesktopAdapter`. The real adapter is a native helper process
(``caberos-desktop-helper``, JSON-RPC over stdio); tests and helper-less
development use :class:`FixtureAdapter`. Unsupported platforms report
``unavailable`` — never a silent fallback.
"""
