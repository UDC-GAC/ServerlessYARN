## Module defaults collection
This is a collection of action plugins that add default args to the tasks of some modules, read from the `global_module_defaults` variable.

It works like the `module_defaults` keyword, but since the defaults are taken from a regular variable, they do not need to be repeated in each play: defining the variable (e.g., in a vars file loaded by all plays) is enough.

### Usage
List this collection in the `collections` keyword of the play, **before** any other collection that wraps the same modules:
```yaml
- hosts: all
  collections:
    - es_udc_gac.module_defaults
    - es_udc_gac.smart_sharedfs
  vars:
    global_module_defaults:
      shell:
        executable: /bin/bash
      synchronize:
        use_ssh_args: yes
```

For each task, the args defined for its module (by its short name, e.g., `shell`) are added to the task args, unless the task already sets them. Values may contain templates.

Then, the task is handed over to the action plugin or module that Ansible would have resolved without this collection: the next one with the same name in the `collections` list (e.g., `es_udc_gac.smart_sharedfs.synchronize`), or else the builtin one. This way, it can be combined with other collections that wrap the same modules.

### Modules currently supported
- shell
- synchronize

### Adding a module
Add an action plugin named after the module (e.g., `plugins/action/copy.py`):
```python
from ._module_defaults import ModuleDefaultsBase

class ActionModule(ModuleDefaultsBase):
    pass
```
If the module accepts a free-form command (e.g., `command: echo hi`), also set `supports_raw_params = True` in the class (required since ansible-core 2.19).

### Limitations
- Modules called by their fully-qualified collection name (e.g., `ansible.builtin.shell`) do not get these defaults.
- Collections listed before this one in the `collections` keyword are resolved first, so their wrappers do not get these defaults.
