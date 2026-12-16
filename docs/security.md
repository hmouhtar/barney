# Trust model

Barney is designed for one trusted operator. An authorized Telegram user
can instruct either agent to change files in mounted projects. Use a private
group. Restrict group membership. Test the configuration with a temporary
project before you mount a working repository.

## Access controls

| Surface | What Barney checks | What the operator controls |
| --- | --- | --- |
| [Telegram](../bridge/barney_bridge/bot.py) | The bridge checks the group ID and sender ID. The topic determines the working directory. | Everyone in the group can read replies. Keep membership small. Review quoted messages, attachments and project instructions before asking an agent to act on them. |
| [Docker](../docker-compose.yml) | By default, Docker binds the dashboard and noVNC ports to the host loopback interface. | The container runs privileged for nested Docker. Its writable mounts include the source checkout. Review host scripts before running them. Keep unrelated projects off the mount list. |
| [Agent processes](../bridge/barney_bridge/) | Each folder has distinct session identifiers and queues. | Both runners bypass interactive approval checks. They share a filesystem and can read files available to the container user. Use a separate machine or VM for work you do not trust. |
| [Mac channel](mac-helper.md) | The channel checks a shared token, tracks request IDs and accepts a single active job. | The native worker uses Mac permissions. Its supervisor can confirm the development channel warning and the documented SketchUp-only prompt. Review those settings before enabling it. |
| [SketchUp](sketchup.md) | The plugin authenticates requests and listens on loopback. | The Ruby API runs as the signed-in Mac user. The shared token is accessible to the container. Enable this integration only on a trusted host. |

The [desktop launcher](../container/desktop.sh) starts x11vnc without
a password. Anyone who can reach that desktop can act in the browser.
Keep untrusted containers off this network. Verify access controls before
enabling the optional desktop tunnel. Check Tailscale policy separately. A loopback port in Compose describes
only the direct host binding. See [Docker's runtime privilege documentation](https://docs.docker.com/engine/containers/run/#runtime-privilege-and-linux-capabilities)
for the scope of privileged mode.

## Data on disk

- Keep `.env`, the Compose override and bridge `config.env` private. Use
  mode `600` for files with credentials. Give the bridge home directory mode
  `700`. The bridge drops inherited Telegram token variables at startup.
  A process that can read the home volume can still read its files.
- Keep project histories, inbox attachments, scheduled prompts, the reply
  outbox, Mac job records and logs out of public repositories. A mounted
  project can have its own Git index. Check it separately before publishing.
- The Mac supervisor classifies terminal activity locally. Shared status
  contains the reason and suggested action. Inspect the terminal on the Mac
  if you need more context. The Telegram bridge omits commands, search
  queries and URLs from tool labels. Agent text and returned files still
  need review. See the [OWASP logging guidance](https://cheatsheetseries.owasp.org/cheatsheets/Logging_Cheat_Sheet.html#data-to-exclude).
- Back up the home volume and project folders before a reset. The host
  command `./barney nuke` deletes named volumes.

## Publication checks

Review the complete outgoing history. A clean final tree can still carry
earlier commits with private data. Run these checks from the repository root
with Gitleaks installed.

```sh
git status --short --branch
git log --oneline origin/main..HEAD
git diff --stat origin/main...HEAD
git diff --cached --check
gitleaks git --redact --log-opts="--all" .
```

Check customer names, internal hostnames and model paths manually. Secret
scanners have limited coverage of that information. If a credential was
exposed, revoke or rotate it before publishing. Preserve local history and
prepare a reviewed clean branch when older commits contain private context.
