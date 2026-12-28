"""What was checked and approved is what is deployed.

Every step of a pipeline may write to its artifact bucket, and an approval can wait for days. So a
later run's code could replace the files of a run that is waiting. The steps that deploy after an
approval therefore check the files against a hash CodePipeline recorded before it.

The hashing runs in Node, which every step that needs it has.
"""

from __future__ import annotations

import shlex

#: The list of every file and its hash, written into the assembly itself.
LIST_FILE = "assembly.sha256.json"
#: The variable the assembly step exports, and the deploy gets: the hash of that list.
ASSEMBLY_SHA256_VAR = "ASSEMBLY_SHA256"

# seal: write the list and print its hash. check: the list has the given hash, and every file
#   present is in it, unchanged. A listed file may be missing only if its path has a dot-name,
#   which an artifact upload may leave out; the deploy fails by itself if it needed that file.
# digest: print the hash of the list without writing it. verify: that hash is the given one.
# Links are followed: an artifact may hold a link's target instead of the link.
_SCRIPT = r"""
const fs = require("fs"), path = require("path"), crypto = require("crypto");
const [mode, dir, want] = process.argv.slice(1), LIST = "assembly.sha256.json";
const fail = (why) => { console.error("REFUSED: " + why); process.exit(1); };
const sha = (data) => crypto.createHash("sha256").update(data).digest("hex");
const shaFile = (file) => {
  const hash = crypto.createHash("sha256"), fd = fs.openSync(file, "r"), buffer = Buffer.alloc(1 << 20);
  for (let n; (n = fs.readSync(fd, buffer, 0, buffer.length, null)) > 0;) hash.update(buffer.subarray(0, n));
  fs.closeSync(fd);
  return hash.digest("hex");
};
const files = new Map();
(function walk(at, prefix) {
  for (const name of fs.readdirSync(at)) {
    const file = path.join(at, name), stat = fs.statSync(file, { throwIfNoEntry: false });
    if (stat && stat.isDirectory()) walk(file, prefix + name + "/");
    else if (stat && stat.isFile() && prefix + name !== LIST) files.set(prefix + name, shaFile(file));
  }
})(dir, "");
if (!files.size) fail("no files in " + dir);
const list = JSON.stringify([...files].sort((a, b) => (a[0] < b[0] ? -1 : 1)));
if (mode === "seal") { fs.writeFileSync(path.join(dir, LIST), list); console.log(sha(list)); }
else if (mode === "digest") console.log(sha(list));
else {
  if (!/^[0-9a-f]{64}$/.test(want || "")) fail("no recorded hash to check the files against");
  if (mode === "verify") { if (sha(list) !== want) fail("the files are not the ones that were approved"); }
  else if (mode === "check") {
    const raw = fs.readFileSync(path.join(dir, LIST));
    if (sha(raw) !== want) fail("the file list is not the one this run recorded");
    const listed = new Map(JSON.parse(raw));
    for (const [name, hash] of files) if (listed.get(name) !== hash) fail(name + " is not the file this run built");
    for (const name of listed.keys())
      if (!files.has(name) && !name.split("/").some((part) => part.startsWith("."))) fail(name + " is missing");
  } else fail("unknown mode " + mode);
  console.log("The files are the ones this run recorded.");
}
"""


def _node(mode: str, directory: str, variable: str | None = None) -> str:
    command = f"node -e {shlex.quote(_SCRIPT.strip())} {mode} {shlex.quote(directory)}"
    return command + (f' "${variable}"' if variable else "")


def seal_commands(directory: str) -> list[str]:
    """After synthesis: list the assembly's files and export the hash of the list. ``directory``
    is relative to the source, wherever the step's own commands ended."""
    return [
        f'cd "$CODEBUILD_SRC_DIR" && {ASSEMBLY_SHA256_VAR}=$({_node("seal", directory)})',
        f'test -n "${ASSEMBLY_SHA256_VAR}" || {{ echo "could not hash the assembly"; exit 1; }}',
        f"export {ASSEMBLY_SHA256_VAR}",
    ]


def check_command(directory: str) -> str:
    """Before the deploy: refuse an assembly that is not the one this run built."""
    return _node("check", directory, ASSEMBLY_SHA256_VAR)


def digest_commands(directory: str, variable: str) -> list[str]:
    return [
        f'{variable}=$({_node("digest", directory)})',
        f'test -n "${variable}" || {{ echo "could not hash the files"; exit 1; }}',
        f"export {variable}",
    ]


def verify_command(directory: str, variable: str) -> str:
    return _node("verify", directory, variable)
