#!/usr/bin/python
# -*- coding: utf-8 -*-

DOCUMENTATION = r'''
---
module: image_fingerprint
short_description: Decide whether an Apptainer image must be rebuilt based on its build inputs
description:
  - Computes a fingerprint of the build inputs of an Apptainer image, made of
    (1) the rendered definition file, ignoring blank lines and lines whose first non-blank character is '#',
    (2) the content, relative path and permissions of every file imported through the '%files' section(s) of the definition file (plus any 'extra_inputs'), and
    (3) the fingerprint of the parent image, read from its build info file.
  - Since the parent fingerprint is part of the child fingerprint, any change in an image transitively propagates to all its descendants.
  - The fingerprint is stored after each build in a build info file next to the image ('<image name without extension>.buildinfo.json').
    An image is rebuilt when it is missing, when it has no build info or when the stored fingerprint differs from the computed one.
  - Previous builds can be kept in a cache, indexed by their recipe hash, so going back to a previous set of build inputs restores
    the previous image instead of rebuilding it.
options:
  action:
    description:
      - C(check) computes the fingerprint and reports whether the image must be rebuilt, restored from cache or adopted (read-only).
      - C(stash) moves the current image and its build info into the cache (or removes them) so that a new image can be built.
      - C(restore) stashes the current image and restores the cached image matching C(recipe_hash).
      - C(record) writes the build info file of a freshly built (or adopted) image and prunes the cache.
    choices: [check, stash, restore, record]
    default: check
  image:
    description: Path of the image (.sif) file.
    required: true
  definition:
    description: Path of the rendered definition file. Required for C(check) and C(record).
  build_dir:
    description: Working directory of the build, used to resolve relative paths in '%files'. Defaults to the directory of C(definition).
  parent_image:
    description: Path of the parent image (.sif) file, if any. Its build info file must exist.
  extra_inputs:
    description: Additional files or directories to be considered build inputs (e.g., files used in '%setup' that are not listed in '%files').
    type: list
  excludes:
    description: Glob patterns matched against each file/directory name; matches are not considered build inputs.
    type: list
    default: ['.git', '__pycache__', '*.pyc']
  cache_dir:
    description: Directory where previous builds of this image are kept (one subdirectory per recipe hash).
  cache_keep:
    description: Number of previous builds kept in C(cache_dir). 0 disables the cache.
    default: 0
  force:
    description:
      - With C(check), the image is reported as requiring a rebuild regardless of its inputs (the cache is ignored).
      - With C(stash), the current image is discarded instead of cached.
      - With C(record), a random nonce is added to the fingerprint so that children images are also rebuilt.
    default: false
  adopt:
    description: With C(check), an existing image without build info is adopted (its build info is created as is) instead of rebuilt.
    default: false
  recipe_hash:
    description: Recipe hash of the cached image to restore. Required for C(restore).
  app_type:
    description: Informative name of the image type, stored in the build info file.
'''

RETURN = r'''
fingerprint:
  description: Fingerprint that would be exposed to children images if the image matched the current inputs.
recipe_hash:
  description: Hash of the build inputs (definition, files and parent fingerprint).
needs_rebuild:
  description: Whether the image must be (re)built (only for C(check)).
cache_hit:
  description: Whether a cached image matching the current inputs exists and can be restored instead of rebuilt (only for C(check)).
adopt:
  description: Whether the existing image should be adopted without rebuilding it (only for C(check)).
reasons:
  description: Human-readable reasons explaining the decision.
'''

import datetime
import difflib
import fnmatch
import glob
import hashlib
import json
import os
import re
import shlex
import shutil
import stat
import uuid

from ansible.module_utils.basic import AnsibleModule

BUILDINFO_FORMAT = 1
BUILDINFO_SUFFIX = ".buildinfo.json"
HASH_PREFIX = "sha256:"
CHUNK_SIZE = 1024 * 1024
MAX_LISTED_CHANGES = 15
MAX_DIFF_LINES = 40

# Section names allowed in Apptainer definition files ('%app*' sections are matched separately)
DEF_SECTIONS = {"setup", "files", "environment", "post", "runscript", "startscript", "test", "labels", "help", "arguments"}
SECTION_RE = re.compile(r'^\s*%([A-Za-z]+)\b(.*)$')


class FingerprintError(Exception):
    pass


## Hashing helpers
def sha256_str(data):
    return HASH_PREFIX + hashlib.sha256(data.encode("utf-8")).hexdigest()


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(CHUNK_SIZE), b""):
            h.update(chunk)
    return HASH_PREFIX + h.hexdigest()


def strip_prefix(hash_value):
    return hash_value[len(HASH_PREFIX):] if hash_value.startswith(HASH_PREFIX) else hash_value


def short(hash_value):
    return strip_prefix(hash_value or "none")[:12]


## Build info helpers
def buildinfo_path(image):
    return os.path.splitext(image)[0] + BUILDINFO_SUFFIX


def read_buildinfo(image):
    path = buildinfo_path(image)
    if not os.path.isfile(path):
        return None
    try:
        with open(path) as f:
            info = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(info, dict) or info.get("format") != BUILDINFO_FORMAT or "recipe_hash" not in info:
        return None
    return info


def write_json_atomic(path, data):
    tmp_path = path + ".tmp"
    with open(tmp_path, "w") as f:
        json.dump(data, f, indent=2, sort_keys=True)
        f.write("\n")
    os.replace(tmp_path, path)


def image_stat(image):
    st = os.stat(image)
    return {"size": st.st_size, "mtime": int(st.st_mtime)}


## Definition file parsing
def section_name(line):
    match = SECTION_RE.match(line)
    if not match:
        return None
    name = match.group(1)
    if name in DEF_SECTIONS or name.startswith("app"):
        return name, match.group(2).strip()
    return None


def normalize_definition(text):
    """Drop blank lines, comment lines and trailing whitespace. Inline comments are kept on purpose,
    since a '#' may be part of the actual content (e.g., inside a string in '%post')."""
    lines = []
    for raw_line in text.splitlines():
        line = raw_line.rstrip()
        stripped = line.lstrip()
        if not stripped or stripped.startswith("#"):
            continue
        lines.append(line)
    return "\n".join(lines) + "\n"


def files_section_sources(normalized_definition):
    """Return the source paths of the '%files' sections (as written in the definition file)"""
    sources = []
    in_files = False
    for line in normalized_definition.splitlines():
        section = section_name(line)
        if section is not None:
            name, args = section
            # '%files from <stage>' copies files from another build stage, not from the host
            in_files = (name == "files" and not args.startswith("from"))
            continue
        if not in_files:
            continue
        try:
            tokens = shlex.split(line)
        except ValueError:
            tokens = line.split()
        if tokens:
            sources.append(tokens[0])
    return sources


## Input files hashing
class InputCollector(object):

    def __init__(self, build_dir, excludes, excluded_paths):
        self.build_dir = os.path.realpath(build_dir)
        self.excludes = excludes or []
        self.excluded_paths = set(os.path.realpath(p) for p in excluded_paths if p)
        self.manifest = {}
        self.missing = []

    def _display_path(self, path):
        real_path = os.path.realpath(path) if not os.path.islink(path) else os.path.abspath(path)
        if real_path == self.build_dir or real_path.startswith(self.build_dir + os.sep):
            return os.path.relpath(real_path, self.build_dir)
        return real_path

    def _is_excluded(self, path):
        if os.path.realpath(path) in self.excluded_paths:
            return True
        name = os.path.basename(path.rstrip(os.sep))
        return any(fnmatch.fnmatch(name, pattern) for pattern in self.excludes)

    def _add_file(self, path):
        key = self._display_path(path)
        if os.path.islink(path):
            self.manifest[key] = "link:" + os.readlink(path)
        else:
            mode = stat.S_IMODE(os.stat(path).st_mode)
            self.manifest[key] = "{0:o}:{1}".format(mode, strip_prefix(sha256_file(path)))

    def _add_tree(self, root):
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            kept_dirs = []
            for d in sorted(dirnames):
                full = os.path.join(dirpath, d)
                if self._is_excluded(full):
                    continue
                if os.path.islink(full):
                    self._add_file(full)  # symlinked directories are recorded as links, not followed
                else:
                    kept_dirs.append(d)
            dirnames[:] = kept_dirs
            for f in sorted(filenames):
                full = os.path.join(dirpath, f)
                if not self._is_excluded(full):
                    self._add_file(full)

    def add_source(self, source):
        path = source if os.path.isabs(source) else os.path.join(self.build_dir, source)
        matches = sorted(glob.glob(path)) if any(c in path for c in "*?[") else [path]
        matches = [m for m in matches if os.path.lexists(m)]
        if not matches:
            self.missing.append(source)
            self.manifest[self._display_path(path)] = "missing"
            return
        for match in matches:
            if self._is_excluded(match):
                continue
            if os.path.isdir(match) and not os.path.islink(match):
                self._add_tree(match)
            else:
                self._add_file(match)

    def files_hash(self):
        return sha256_str(json.dumps(sorted(self.manifest.items())))


## Fingerprint computation
def compute_state(params):
    image = params["image"]
    definition = params["definition"]
    if not definition:
        raise FingerprintError("'definition' is required for action '{0}'".format(params["action"]))
    if not os.path.isfile(definition):
        raise FingerprintError("Definition file '{0}' does not exist".format(definition))
    build_dir = params["build_dir"] or os.path.dirname(os.path.abspath(definition))

    with open(definition) as f:
        normalized = normalize_definition(f.read())
    definition_hash = sha256_str(normalized)

    collector = InputCollector(build_dir, params["excludes"],
                               excluded_paths=[image, buildinfo_path(image), definition, params["cache_dir"]])
    for source in files_section_sources(normalized):
        collector.add_source(source)
    for source in params["extra_inputs"] or []:
        collector.add_source(source)
    files_hash = collector.files_hash()

    parent = None
    if params["parent_image"]:
        parent_info = read_buildinfo(params["parent_image"])
        if parent_info is None:
            raise FingerprintError(
                "Parent image '{0}' has no valid build info file ('{1}'); build the parent image first "
                "(or adopt it with image_adopt_existing=true)".format(params["parent_image"], buildinfo_path(params["parent_image"])))
        parent = {"image": params["parent_image"], "app_type": parent_info.get("app_type"), "fingerprint": parent_info["fingerprint"]}

    recipe_hash = sha256_str(json.dumps({
        "format": BUILDINFO_FORMAT,
        "definition": definition_hash,
        "files": files_hash,
        "parent": parent["fingerprint"] if parent else None,
    }, sort_keys=True))

    return {
        "definition_text": normalized,
        "definition_hash": definition_hash,
        "files_hash": files_hash,
        "inputs": collector.manifest,
        "missing_inputs": collector.missing,
        "parent": parent,
        "recipe_hash": recipe_hash,
    }


def explain_changes(old_info, state):
    reasons = []
    if old_info.get("definition_hash") != state["definition_hash"]:
        reasons.append("definition file changed")
        diff = list(difflib.unified_diff(
            (old_info.get("definition") or "").splitlines(), state["definition_text"].splitlines(),
            fromfile="previous", tofile="current", lineterm="", n=1))
        if diff:
            reasons.extend("  " + line for line in diff[:MAX_DIFF_LINES])
            if len(diff) > MAX_DIFF_LINES:
                reasons.append("  ... ({0} more diff lines)".format(len(diff) - MAX_DIFF_LINES))

    if old_info.get("files_hash") != state["files_hash"]:
        old_inputs, new_inputs = old_info.get("inputs") or {}, state["inputs"]
        changes = (["added: " + p for p in sorted(set(new_inputs) - set(old_inputs))] +
                   ["removed: " + p for p in sorted(set(old_inputs) - set(new_inputs))] +
                   ["modified: " + p for p in sorted(set(old_inputs) & set(new_inputs)) if old_inputs[p] != new_inputs[p]])
        reasons.append("imported files changed ({0} change(s))".format(len(changes)))
        reasons.extend("  " + c for c in changes[:MAX_LISTED_CHANGES])
        if len(changes) > MAX_LISTED_CHANGES:
            reasons.append("  ... and {0} more".format(len(changes) - MAX_LISTED_CHANGES))

    old_parent = (old_info.get("parent") or {}).get("fingerprint")
    new_parent = state["parent"]["fingerprint"] if state["parent"] else None
    if old_parent != new_parent:
        parent_name = (state["parent"] or {}).get("app_type") or "parent"
        reasons.append("parent image '{0}' changed ({1} -> {2})".format(parent_name, short(old_parent), short(new_parent)))

    if not reasons:
        reasons.append("build inputs changed")
    return reasons


## Cache helpers
def cache_entry_dir(cache_dir, recipe_hash):
    return os.path.join(cache_dir, strip_prefix(recipe_hash))


def find_cache_entry(cache_dir, image, recipe_hash):
    if not cache_dir:
        return None
    entry = cache_entry_dir(cache_dir, recipe_hash)
    cached_image = os.path.join(entry, os.path.basename(image))
    cached_info = read_buildinfo(cached_image)
    if os.path.isfile(cached_image) and cached_info is not None and cached_info["recipe_hash"] == recipe_hash:
        return entry
    return None


def prune_cache(cache_dir, keep):
    removed = []
    if not cache_dir or not os.path.isdir(cache_dir):
        return removed
    entries = [os.path.join(cache_dir, e) for e in os.listdir(cache_dir) if os.path.isdir(os.path.join(cache_dir, e))]
    entries.sort(key=lambda e: os.stat(e).st_mtime, reverse=True)
    for entry in entries[max(keep, 0):]:
        shutil.rmtree(entry, ignore_errors=True)
        removed.append(entry)
    return removed


def move_pair(src_image, dst_image):
    """Move an image and its build info file (shutil.move preserves the modification time)"""
    shutil.move(src_image, dst_image)
    if os.path.isfile(buildinfo_path(src_image)):
        shutil.move(buildinfo_path(src_image), buildinfo_path(dst_image))


def remove_pair(image):
    for path in (image, buildinfo_path(image)):
        if os.path.lexists(path):
            os.remove(path)


def stash_current(image, cache_dir, cache_keep, discard):
    """Move the current image out of the way, caching it when possible. Returns a description of the operation or None."""
    info = read_buildinfo(image)
    if not os.path.isfile(image):
        if os.path.isfile(buildinfo_path(image)):
            os.remove(buildinfo_path(image))
            return "removed orphan build info file"
        return None
    if discard or not cache_dir or cache_keep <= 0 or info is None:
        remove_pair(image)
        return "removed previous image"
    entry = cache_entry_dir(cache_dir, info["recipe_hash"])
    if os.path.isdir(entry):
        shutil.rmtree(entry)
    os.makedirs(entry)
    move_pair(image, os.path.join(entry, os.path.basename(image)))
    os.utime(entry, None)  # the cache is pruned by entry modification time (most recently stored first)
    prune_cache(cache_dir, cache_keep)
    return "cached previous image as {0}".format(short(info["recipe_hash"]))


## Actions
def action_check(params):
    image = params["image"]
    state = compute_state(params)
    info = read_buildinfo(image)
    reasons, warnings = [], []
    needs_rebuild, adopt, cache_hit = False, False, False

    if state["missing_inputs"]:
        warnings.append("Some inputs listed in '%files' do not exist: {0}".format(", ".join(state["missing_inputs"])))

    if params["force"]:
        needs_rebuild = True
        reasons.append("rebuild forced")
    elif not os.path.isfile(image):
        needs_rebuild = True
        reasons.append("image does not exist")
    elif info is None:
        if params["adopt"]:
            adopt = True
            reasons.append("existing image without build info will be adopted as is")
        else:
            needs_rebuild = True
            reasons.append("existing image has no build info")
    elif info["recipe_hash"] != state["recipe_hash"]:
        needs_rebuild = True
        reasons.extend(explain_changes(info, state))
    else:
        reasons.append("image is up to date")
        recorded_stat = info.get("image_stat")
        if recorded_stat and recorded_stat != image_stat(image):
            warnings.append("Image '{0}' seems to have been modified outside of the playbook (size/mtime differ from its build info); "
                            "it is kept since its build inputs did not change".format(image))

    if needs_rebuild and not params["force"]:
        entry = find_cache_entry(params["cache_dir"], image, state["recipe_hash"])
        if entry:
            cache_hit = True
            reasons.append("a cached image matching the current build inputs will be restored ({0})".format(short(state["recipe_hash"])))

    return {
        "changed": False,
        "needs_rebuild": needs_rebuild and not cache_hit,
        "cache_hit": cache_hit,
        "adopt": adopt,
        "reasons": reasons,
        "warnings": warnings,
        "recipe_hash": state["recipe_hash"],
        "fingerprint": info["fingerprint"] if (info and info["recipe_hash"] == state["recipe_hash"]) else state["recipe_hash"],
        "definition_hash": state["definition_hash"],
        "files_hash": state["files_hash"],
        "parent_fingerprint": state["parent"]["fingerprint"] if state["parent"] else None,
        "inputs_count": len(state["inputs"]),
    }


def action_stash(params, check_mode):
    if check_mode:
        return {"changed": os.path.lexists(params["image"]), "msg": "check mode"}
    msg = stash_current(params["image"], params["cache_dir"], params["cache_keep"], params["force"])
    return {"changed": msg is not None, "msg": msg or "nothing to stash"}


def action_restore(params, check_mode):
    image, recipe_hash = params["image"], params["recipe_hash"]
    if not recipe_hash:
        raise FingerprintError("'recipe_hash' is required for action 'restore'")
    entry = find_cache_entry(params["cache_dir"], image, recipe_hash)
    if entry is None:
        raise FingerprintError("No cached image found for recipe {0} in '{1}'".format(short(recipe_hash), params["cache_dir"]))
    if check_mode:
        return {"changed": True, "msg": "check mode"}
    # Move the cached entry aside first, since stashing the current image may prune the cache
    staging_image = image + ".restoring"
    move_pair(os.path.join(entry, os.path.basename(image)), staging_image)
    shutil.rmtree(entry, ignore_errors=True)
    stash_msg = stash_current(image, params["cache_dir"], params["cache_keep"], discard=False)
    move_pair(staging_image, image)
    return {"changed": True, "msg": "restored cached image {0}{1}".format(short(recipe_hash), "; " + stash_msg if stash_msg else "")}


def action_record(params, check_mode):
    image = params["image"]
    if not os.path.isfile(image):
        raise FingerprintError("Cannot record build info: image '{0}' does not exist".format(image))
    state = compute_state(params)
    nonce = uuid.uuid4().hex if params["force"] else None
    fingerprint = sha256_str(state["recipe_hash"] + ":" + nonce) if nonce else state["recipe_hash"]
    info = {
        "format": BUILDINFO_FORMAT,
        "app_type": params["app_type"],
        "image": os.path.basename(image),
        "fingerprint": fingerprint,
        "recipe_hash": state["recipe_hash"],
        "definition_hash": state["definition_hash"],
        "files_hash": state["files_hash"],
        "forced_nonce": nonce,
        "adopted": params["adopt"],
        "parent": state["parent"],
        "definition": state["definition_text"],
        "inputs": state["inputs"],
        "image_stat": image_stat(image),
        "recorded_at": datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat(),
    }
    if check_mode:
        return {"changed": True, "fingerprint": fingerprint, "recipe_hash": state["recipe_hash"]}
    write_json_atomic(buildinfo_path(image), info)
    pruned = prune_cache(params["cache_dir"], params["cache_keep"])
    return {"changed": True, "fingerprint": fingerprint, "recipe_hash": state["recipe_hash"], "buildinfo": buildinfo_path(image), "pruned_cache_entries": pruned}


def run_module():
    module_args = dict(
        action=dict(type="str", default="check", choices=["check", "stash", "restore", "record"]),
        image=dict(type="path", required=True),
        definition=dict(type="path", required=False, default=None),
        build_dir=dict(type="path", required=False, default=None),
        parent_image=dict(type="path", required=False, default=None),
        extra_inputs=dict(type="list", elements="path", required=False, default=[]),
        excludes=dict(type="list", elements="str", required=False, default=[".git", "__pycache__", "*.pyc"]),
        cache_dir=dict(type="path", required=False, default=None),
        cache_keep=dict(type="int", required=False, default=0),
        force=dict(type="bool", required=False, default=False),
        adopt=dict(type="bool", required=False, default=False),
        recipe_hash=dict(type="str", required=False, default=None),
        app_type=dict(type="str", required=False, default=None),
    )
    module = AnsibleModule(argument_spec=module_args, supports_check_mode=True)
    params = dict(module.params)
    # Empty strings are passed by the playbook when there is no parent or no cache
    for key in ("parent_image", "cache_dir", "build_dir"):
        params[key] = params[key] or None

    try:
        if params["action"] == "check":
            result = action_check(params)
        elif params["action"] == "stash":
            result = action_stash(params, module.check_mode)
        elif params["action"] == "restore":
            result = action_restore(params, module.check_mode)
        else:
            result = action_record(params, module.check_mode)
    except (FingerprintError, OSError) as e:
        module.fail_json(msg=str(e))

    for warning in result.pop("warnings", []):
        module.warn(warning)
    module.exit_json(**result)


def main():
    run_module()


if __name__ == "__main__":
    main()
