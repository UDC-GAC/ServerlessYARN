# plugins/action/_module_defaults.py
from ansible.errors import AnsibleActionFail
from ansible.plugins.action import ActionBase
from ansible.utils.vars import merge_hash

# Variable holding the default args of each module, keyed by its short name (e.g., 'shell')
# It works like the 'module_defaults' keyword, but it is read from the task vars, so it does not need to be set in each play
MODULE_DEFAULTS_VARNAME = "global_module_defaults"


class ModuleDefaultsBase(ActionBase):
    """
    Base for action plugins that add the args defined in 'global_module_defaults' for their module
    to the task args (unless the task already sets them), and then hand the task over to the action
    plugin or module that Ansible would have resolved without this collection: the next one with the
    same name in the 'collections' search list of the task (e.g., a wrapper from another collection),
    or else the builtin one (ansible.legacy).

    Subclasses only need to be named after the module they handle (e.g., 'shell.py').
    """
    # Async and check mode are validated by the next action plugin, or handled here when running a module directly
    _supports_async = True
    _supports_check_mode = True

    def _get_own_names(self):
        # Plugin modules are named like 'ansible_collections.<namespace>.<collection>.plugins.action.<name>'
        parts = type(self).__module__.split('.')
        return '.'.join(parts[1:3]), parts[-1]

    def _get_module_defaults(self, name, task_vars):
        all_defaults = (task_vars or {}).get(MODULE_DEFAULTS_VARNAME)
        if not all_defaults or name not in all_defaults:
            return {}
        # Only the defaults of this module are templated, so that other entries cannot break it
        defaults = self._templar.template(all_defaults[name])
        if not isinstance(defaults, dict):
            raise AnsibleActionFail(f"'{MODULE_DEFAULTS_VARNAME}.{name}' must be a dictionary, got {type(defaults).__name__}")
        return defaults

    def _find_next(self, own_collection, name):
        """
        Find the action plugin (or else the module) that would handle the task if this collection was
        not in the search list. Returns (is_action, fqcn).
        """
        collections = list(self._task.collections or [])
        if own_collection in collections:
            collections = collections[collections.index(own_collection) + 1:]
        if 'ansible.legacy' not in collections and 'ansible.builtin' not in collections:
            collections.append('ansible.legacy')

        # Same precedence as Ansible: action plugins first, then modules
        for is_action, loader in ((True, self._shared_loader_obj.action_loader), (False, self._shared_loader_obj.module_loader)):
            for collection in collections:
                context = loader.find_plugin_with_context(f"{collection}.{name}")
                if context.resolved:
                    return is_action, context.resolved_fqcn
        raise AnsibleActionFail(f"Could not find an action plugin or module named '{name}' after {own_collection} in {collections}")

    def _run_action(self, fqcn, task_vars):
        action_plugin = self._shared_loader_obj.action_loader.get(
            fqcn,
            task=self._task,
            connection=self._connection,
            play_context=self._play_context,
            loader=self._loader,
            templar=self._templar,
            shared_loader_obj=self._shared_loader_obj,
        )
        return action_plugin.run(task_vars=task_vars)

    def _run_module(self, fqcn, tmp, task_vars):
        # Same as the 'normal' action plugin, which Ansible uses for modules without their own action plugin
        result = super(ModuleDefaultsBase, self).run(tmp, task_vars)
        wrap_async = self._task.async_val and not self._connection.has_native_async
        result = merge_hash(result, self._execute_module(module_name=fqcn, task_vars=task_vars, wrap_async=wrap_async))
        if not wrap_async:
            self._remove_tmp_path(self._connection._shell.tmpdir)
        return result

    def run(self, tmp=None, task_vars=None):
        own_collection, name = self._get_own_names()

        defaults = self._get_module_defaults(name, task_vars)
        if defaults:
            # Args set in the task take precedence over the defaults
            self._task.args = {**defaults, **self._task.args}

        is_action, fqcn = self._find_next(own_collection, name)
        if is_action:
            return self._run_action(fqcn, task_vars)
        return self._run_module(fqcn, tmp, task_vars)
