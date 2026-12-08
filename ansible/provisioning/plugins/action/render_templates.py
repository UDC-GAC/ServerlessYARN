# Render several templates into the server (Ansible controller) in a single task
#
# The builtin 'template' action executes a module for each file (~0.3s per file even on localhost), which adds up when
# looping over many files in the critical path of app startup. This action renders the templates with the 'template'
# lookup (the same rendering and variables as the 'template' module) and writes them directly from the controller process.
#
# Hence, it ALWAYS writes on the controller (i.e., the server), regardless of the task host. It is intended for templated
# files that are stored in a temporary directory of the server and then synchronized to the hosts/containers.
# Use 'delegate_to: localhost' and 'run_once' in the task to make this explicit.
#
# Options:
#   files: list of single templates, as {src: <template path>, dest: <destination file path>}
#   dirs: list of directories whose files are all rendered recursively, as {src: <dir path>, dest: <dir path>, excludes: [<patterns>]}
#         - 'excludes' are shell-style patterns matched against file names (e.g., '*.jar'), such files are not rendered
#         - hidden files and symlinks are skipped (same as the 'find' module defaults)
#   mode: 'preserve' (default) to set the permissions of the source file on the destination file, or 'default' to use the umask
#
# Returns:
#   files: list of {src, dest, path[, dir]} for each rendered file, 'path' being relative to the source directory it was found in
#          (or the file name for 'files' entries), which is useful to exclude templated files from other copies (e.g., rsync)
#          Files rendered from 'dirs' also include 'dir', the destination directory they were rendered into
#   changed: true if any destination file was created or modified
#
# Example:
#   - name: Render config files
#     delegate_to: localhost
#     run_once: yes
#     render_templates:
#       files:
#         - { src: "{{ templates_dir }}/bigdata/hadoop/core-site.xml", dest: "{{ app_tmpdir }}/core-site.xml" }
#       dirs:
#         - { src: "{{ runtime_files_src }}", dest: "{{ runtime_files_dest }}", excludes: ["*.jar"] }

import fnmatch
import os
import shutil
import tempfile

from ansible.errors import AnsibleActionFail
from ansible.module_utils.compat.version import LooseVersion
from ansible.release import __version__ as ansible_version
from ansible.module_utils.common.text.converters import to_bytes, to_text
from ansible.plugins.action import ActionBase
from ansible.plugins.loader import lookup_loader


class ActionModule(ActionBase):

    TRANSFERS_FILES = False
    _VALID_ARGS = frozenset(('files', 'dirs', 'mode'))

    def _get_template_lookup(self):
        try:
            return lookup_loader.get('ansible.builtin.template', loader=self._loader, templar=self._templar)
        except TypeError:
            # Newer ansible-core versions may not accept an explicit templar for lookups
            return lookup_loader.get('ansible.builtin.template', loader=self._loader)

    @staticmethod
    def _find_files(src_dir, excludes):
        """List the files to render in a directory (relative paths), skipping hidden files, symlinks and excluded names"""
        found = []
        for root, _, files in os.walk(src_dir):
            for name in files:
                path = os.path.join(root, name)
                if name.startswith('.') or os.path.islink(path) or not os.path.isfile(path):
                    continue
                if any(fnmatch.fnmatch(name, pattern) for pattern in excludes):
                    continue
                found.append(os.path.relpath(path, src_dir))
        return sorted(found)

    @staticmethod
    def _write_if_changed(dest, content, src, preserve_mode, check_mode):
        """Write content into dest (atomically) only if it differs, returns whether the file changed"""
        data = to_bytes(content, errors='surrogate_or_strict')
        changed = True
        if os.path.isfile(dest):
            with open(dest, 'rb') as f:
                changed = f.read() != data
        mode_changed = preserve_mode and (not os.path.exists(dest) or (os.stat(dest).st_mode & 0o7777) != (os.stat(src).st_mode & 0o7777))

        if check_mode or not (changed or mode_changed):
            return changed or mode_changed

        dest_dir = os.path.dirname(dest)
        os.makedirs(dest_dir, exist_ok=True)
        if changed:
            fd, tmp_path = tempfile.mkstemp(dir=dest_dir, prefix='.render_templates.')
            try:
                with os.fdopen(fd, 'wb') as f:
                    f.write(data)
                if not preserve_mode:
                    os.chmod(tmp_path, 0o666 & ~ActionModule._get_umask())
                os.replace(tmp_path, dest)
            except Exception:
                if os.path.exists(tmp_path): os.remove(tmp_path)
                raise
        if preserve_mode:
            shutil.copymode(src, dest)
        return True

    @staticmethod
    def _get_umask():
        umask = os.umask(0)
        os.umask(umask)
        return umask

    def run(self, tmp=None, task_vars=None):
        result = super(ActionModule, self).run(tmp, task_vars)
        task_vars = task_vars or {}

        files = self._task.args.get('files') or []
        dirs = self._task.args.get('dirs') or []
        mode = self._task.args.get('mode', 'preserve')
        if mode not in ('preserve', 'default'):
            raise AnsibleActionFail("'mode' must be 'preserve' or 'default', got '{0}'".format(mode))
        if not isinstance(files, list) or not isinstance(dirs, list):
            raise AnsibleActionFail("'files' and 'dirs' must be lists")

        # Gather the full list of templates to render: (src, dest, path relative to its source)
        to_render = []
        for entry in files:
            if not isinstance(entry, dict) or 'src' not in entry or 'dest' not in entry:
                raise AnsibleActionFail("Each item of 'files' must be a dictionary with 'src' and 'dest', got: {0}".format(entry))
            src, dest = to_text(entry['src']), to_text(entry['dest'])
            to_render.append((src, dest, os.path.basename(dest), None))

        for entry in dirs:
            if not isinstance(entry, dict) or 'src' not in entry or 'dest' not in entry:
                raise AnsibleActionFail("Each item of 'dirs' must be a dictionary with 'src' and 'dest', got: {0}".format(entry))
            src_dir, dest_dir = to_text(entry['src']), to_text(entry['dest'])
            if not os.path.isdir(src_dir):
                raise AnsibleActionFail("Template directory '{0}' does not exist".format(src_dir))
            for rel_path in self._find_files(src_dir, entry.get('excludes') or []):
                to_render.append((os.path.join(src_dir, rel_path), os.path.join(dest_dir, rel_path), rel_path, dest_dir))

        # Render and write them
        lookup = self._get_template_lookup()
        ## Before ansible-core 2.19, 'convert_data=False' is required to keep the output as text (e.g., JSON files are not converted to dictionaries)
        ## Since then, the lookup always returns text and the option is deprecated
        lookup_kwargs = {'convert_data': False} if LooseVersion(ansible_version) < LooseVersion('2.19') else {}
        check_mode = bool(self._play_context.check_mode)
        rendered, changed = [], False
        for src, dest, rel_path, dest_dir in to_render:
            if not os.path.isfile(src):
                raise AnsibleActionFail("Template '{0}' does not exist".format(src))
            try:
                content = lookup.run([src], variables=task_vars, **lookup_kwargs)[0]
                changed |= self._write_if_changed(dest, to_text(content), src, mode == 'preserve', check_mode)
            except Exception as e:
                raise AnsibleActionFail("Error rendering template '{0}' into '{1}': {2}".format(src, dest, to_text(e)))
            rendered.append(dict(src=src, dest=dest, path=rel_path, **({'dir': dest_dir} if dest_dir is not None else {})))

        result.update(dict(changed=changed, files=rendered))
        return result
