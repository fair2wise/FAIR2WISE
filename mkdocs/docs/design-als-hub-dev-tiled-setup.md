# Draft only: Tiled 0.2.21 setup for F2W in the hub dev stack (service principal, API key, a tag F2W owns) (2026-11-30)

Follows `design-als-hub-dev.md`, section 3. Nothing here is applied to the hub checkout or to any running stack. Every
step below was run against Tiled 0.2.21 started from the hub's own `config/tiled/config.yml` (paths remapped to a scratch
directory, no container), and the results are quoted. What I could **not** run is marked "not verified in the container".

Context: the hub's Tiled uses the `dictionary` authenticator (`admin`/`staff`/`user`, only `admin` is a Tiled admin) and
`TagBasedAccessPolicy`. In 0.2.21 tag definitions live in the catalog database; there is no `tags_db`, no HTTP endpoint
and no CLI to define a tag. The supported way is the Python `AccessTagsCompiler` run against the catalog database.

## Rules the steps rely on (Tiled 0.2.21 policy, verified)

- A node written with no tags is tagged `service:<uuid>` (or `user:<id>`): only that principal and admins can read it.
- A tag can be applied only if it is defined **and** the writer is one of its owners (or a Tiled admin).
- A non-admin writer must also hold `read:metadata` and `write:metadata` through the tags it applies, so the F2W principal
  must be a `user` of the tag with a role that grants them, as well as an owner.
- `public` can be applied only by a Tiled admin. `user:` and `service:` tags can never be applied by hand.
- `update_access_tags_tables` deletes every definition absent from the compiled set, **with** the node-tag associations of
  a deleted tag. Every compile must therefore contain the hub's own definitions as well as F2W's.

## Step 0: storage that survives a recreate (hub compose, draft diff)

```diff
   tiled:
     image: ghcr.io/bluesky/tiled:0.2.21
     volumes:
       - ./config/tiled/config.yml:/deploy/config/config.yml:ro
-      - ./tags:/tags:ro
       - ${BEAMLINES_HOST_DIR:-/global/beegfs/beamlines}:/global/beegfs/beamlines:ro
-      - ./tags/sample_compiled_tags.db:/tags/compiled_tags.db:rw
-      - ./tags/sample_compiled_tags.db:/tags/compiled_tags.db:rw
+      - tiled-data:/storage            # /storage/auth.db, /storage/catalog.db, /storage/data (declared, unused today)
```

The config already points the authentication DB, the catalog and `writable_storage` at `/storage`. Without the volume,
a `docker compose up --force-recreate tiled` drops every principal, API key and tag. I verified that a stopped and
restarted server (same `storage/` directory) accepts the same API key.
Not verified in the container: the image runs as user `app`; a new named volume is created root-owned unless the image
already has `/storage`. If `tiled` cannot write, check the uid of `app` with `docker run --rm ghcr.io/bluesky/tiled:0.2.21 id` and `chown` the volume to it once
(`docker run --rm -v als_computing_hub_tiled-data:/s busybox chown -R <uid>:<gid> /s`).

The image's default command is `tiled serve config --host 0.0.0.0 --port 8000 --scalable`; I checked that the hub's
config passes the `--scalable` check (`build_app_from_config(cfg, scalable=True)`).

## Step 1: the service principal and its API key

Run from the host (the hub publishes Tiled on `127.0.0.1:8001`; dev only, `admin/admin` is the hub's dev password):

```sh
B=http://127.0.0.1:8001/api/v1
TOKEN=$(curl -s -d username=admin -d password=admin $B/auth/provider/dictionary/token | jq -r .access_token)

# A service principal with the plain "user" role (not admin).
SVC=$(curl -s -X POST "$B/auth/principal?role=user" -H "Authorization: Bearer $TOKEN")
UUID=$(echo "$SVC" | jq -r .uuid)             # type "service"

# An API key that inherits the principal's scopes. The secret is returned once.
curl -s -X POST "$B/auth/principal/$UUID/apikey" -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"expires_in": null, "scopes": ["inherit"], "note": "fair2wise writer"}' | jq -r .secret > f2w_key.txt
```

Verified result: `whoami` with `Authorization: Apikey <secret>` returns `type: service`, role `user`, and the same key
still worked after a server restart. `expires_in: null` gave a non-expiring key; for anything shared, set an expiry
(seconds) and rotate. The key can also be limited to tags with `"access_tags": ["fair2wise-kg"]` once the tag exists.

Hand the secret to F2W as a file (mode 0600, owner uid 10001); the named volume recipe is in section 6 of the main page:

```sh
docker run --rm -i -v als_computing_hub_f2w-secrets:/s alpine sh -c \
  'umask 077; tr -d "\n" > /s/tiled_writer; chown 10001:10001 /s/tiled_writer' < f2w_key.txt
shred -u f2w_key.txt 2>/dev/null || rm -P f2w_key.txt
```

## Step 2: define the tag `fair2wise-kg` (no `compile_tags`)

The service principal must exist and every dictionary user who should read must have logged in once, because principal
tags (`user:<id>`, `service:<uuid>`) are generated from the auth DB at compile time. Verified: before `staff` and `user`
had logged in they were absent from the compiled tags; after a login and a second compile they were present.

Definitions file: the hub's own YAML **plus** this block (one file, one compile):

```yaml
roles:
  f2w_writer:
    scopes: ["read:metadata", "read:data", "write:metadata", "write:data", "create:node"]
  f2w_reader:
    scopes: ["read:metadata", "read:data"]
tags:
  fair2wise-kg:
    users:
      - name: "<UUID of the service principal>"
        role: f2w_writer
      - name: staff            # dev users; for the real hub, groups or ORCIDs as in the hub's own tags
        role: f2w_reader
      - name: user
        role: f2w_reader
tag_owners:
  fair2wise-kg:
    users:
      - name: "<UUID of the service principal>"
```

Compile script, to be run with **Tiled's own interpreter** against the catalog and auth databases (it replaces the removed
`compile_tags`; it is the 0.2.21 async form of the same compiler):

```python
import asyncio, sys
from tiled.access_control.access_tags import AccessTagsCompiler
from tiled.access_control.scopes import ALL_SCOPES
from tiled.server.settings import DatabaseSettings

definitions, catalog_uri, auth_uri, provider = sys.argv[1:5]

def no_groups(group):            # replace with the hub's ESAF group parser to resolve `groups:` entries
    raise KeyError(group)

async def main():
    compiler = AccessTagsCompiler(
        ALL_SCOPES, definitions, DatabaseSettings(uri=catalog_uri), no_groups,
        authn_database_settings=DatabaseSettings(uri=auth_uri), provider=provider)
    compiler.load_tag_config()
    await compiler.load_principal_tags()   # without this a principal cannot read its own untagged nodes
    await compiler.compile()
    print("compiled:", sorted(compiler.compiled_tags))

asyncio.run(main())
```

Run it with the Tiled service stopped (I only tested it with the server stopped; SQLite has one writer):

```sh
docker compose stop tiled
docker compose run --rm --no-deps \
  -v "$PWD/config/tiled/tag_definitions.yml:/deploy/tag_definitions.yml:ro" \
  -v "$PWD/scripts/compile_tags_0221.py:/deploy/compile_tags_0221.py:ro" \
  tiled python /deploy/compile_tags_0221.py /deploy/tag_definitions.yml \
  sqlite+aiosqlite:////storage/catalog.db sqlite+aiosqlite:////storage/auth.db dictionary
docker compose start tiled
```

(The two file names are proposals. The image has no entrypoint, only a default command, so the `python ...` here replaces it.) Verified output with the local run:
`compiled: ['fair2wise-kg', 'public', 'service:<uuid>', 'user:admin', 'user:<uuid>', 'user:staff', 'user:user']`.
Re-run it (with the full definitions) whenever a principal is added.

## Step 3: check it as F2W will use it (verified results)

With `Authorization: Apikey <secret>` against `/api/graphql`:

| Action | Result |
|---|---|
| `createEntity` with `accessTags: ["fair2wise-kg"]` | created |
| `createLink` with the same tag | created, `accessTags: ["fair2wise-kg"]` |
| `createEntity` with no tags | created, owner-private |
| `createEntity` with an undefined tag | refused: "tag='nope' is not defined" |
| `createEntity` with `public` | refused: only Tiled admins can apply `public` |
| `staff` and `user` list entities | see only the tagged ones (`kg1`, `kg2`) |
| `admin` lists entities | sees everything, including the owner-private one |
| `staff` writes with the tag | refused: "user='staff' is not an owner of tag" |
| `updateEntity` with only `uri` | works, no access field needed |

F2W's own `createEntity`/`createLink` use `accessBlob` today; this table is what the version-aware graph layer
(`design-als-hub-dev-graph-layer.md`) must produce with `accessTags`.

Not verified in the container: Steps 0 and 2 with the real image and volume; Step 2 with the hub's ESAF group parser
(`build_group_parser`); the Traefik path (`tiled.localhost:8000` on hub `main`) with the `buffering-default` middleware.

## Short list of issues for the hub's owners

1. **Double mount.** `docker-compose.yaml` lines 239 and 241 mount `./tags/sample_compiled_tags.db:/tags/compiled_tags.db:rw`
   twice on `tiled`, on top of `./tags:/tags:ro`; the comment above the second one describes a `:U` option that is not there.
2. **Tag compiler on a removed API.** `hub_client.access_control.tiled_tags.compile_tags` calls the synchronous
   `AccessTagsCompiler.compile()` and `.connection.close()`; in Tiled 0.2.21 `compile()` is async and there is no
   `.connection`, and the server reads tags from the catalog database, so the compiled `compiled_tags.db` (commented-out
   `tags_db` in `config/tiled/config.yml`) is never read. All three `/tags` mounts on `tiled` have no effect.
   The compile also deletes any definition that is missing from its input.
3. **No Tiled volume.** `config.yml` keeps `/storage/auth.db`, `/storage/catalog.db` and `/storage/data`, but the `tiled`
   service mounts nothing at `/storage`; `tiled-data` and `filedata` are declared and unused. Everything, API keys
   included, is lost on recreate.
4. `hub_api` and `tiled` both mount the same SQLite file read-write through a VM bind mount.
