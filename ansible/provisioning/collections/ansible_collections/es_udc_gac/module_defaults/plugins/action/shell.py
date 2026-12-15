# plugins/action/shell.py
from ._module_defaults import ModuleDefaultsBase

class ActionModule(ModuleDefaultsBase):
    # Allow the free-form command (e.g., 'shell: echo hi'), required since ansible-core 2.19 for non-builtin actions
    supports_raw_params = True
