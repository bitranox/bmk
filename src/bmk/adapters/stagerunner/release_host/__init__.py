"""Release entries on a git server: which server a remote names, and how to talk to it.

``make release`` pushes the branch and the tag with plain git, which works on any remote. The
release ENTRY (title, notes, attached executables) needs the server's own interface, which this
package holds behind one port:

* :mod:`.port` - :class:`~.port.ReleaseHost`, what the release step needs from a server.
* :mod:`.remote_url` - a git remote's URL, read once for every caller.
* :mod:`.settings` - bmk's ``[gitea]`` configuration section.
* :mod:`.github` - the adapter over the ``gh`` CLI.
* :mod:`.gitea` - the adapter over Gitea's REST API.
* :mod:`.deadline` - the bound on a whole request.
* :mod:`.choose` - the adapter for a remote, or why there is none.
"""

from __future__ import annotations
