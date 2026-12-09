#!/usr/bin/env bash
set -e

## Main variables
scriptDir=$(dirname -- "$(readlink -f -- "$BASH_SOURCE")")
source ${scriptDir}/set_env.sh

CONFIG_MODULE_PATH="${PROVISION_DIR}/config/modules"
## Config modules are discovered from their templates (template.NN-*.yml), which are always present in the repo,
## so that regular modules (NN-*.yml) that do not exist yet can be created from them
CONFIG_MODULE_LIST=()
for template_file in "${CONFIG_MODULE_PATH}"/template.[0-9][0-9]-*.yml; do
    if [ -f "${template_file}" ]; then
        CONFIG_MODULE_LIST+=("${template_file##*/template.}") ## e.g., /path/to/template.01-general.yml --> 01-general.yml
    fi
done
if [ ${#CONFIG_MODULE_LIST[@]} -eq 0 ]; then
    echo "No config module templates found in ${CONFIG_MODULE_PATH}" >&2
    exit 1
fi

## Colors used to print
LIGHT_CYAN="\e[38;5;81m"
YELLOW="\e[1;33m"
RESET="\e[0m"
BANNER_COLOR=${LIGHT_CYAN}
WARNING_COLOR=${YELLOW}

print_usage ()
{
    echo "Usage: $arg0 [-h --> print usage for help] \\"
    echo "       $blnk [-s --> skip inventory load]  \\"
    echo "       $blnk [-d --> reset disks]  \\" # reset disks in order to re-benchmark their performance (requires not skipping inventory load)
    echo "       $blnk [-n --> no install]  \\" # skip the install playbook run (except external dependencies sync)
    echo "       $blnk [-y --> assume yes on confirmation prompts]" # e.g., to continue with LXC as container engine or bridge/ptp network modes without virtual mode in non-interactive runs
}

## Script flags
load_inventory_flag='true'
reset_disks_flag='false'
no_install_flag='false'
assume_yes_flag='false'

while getopts 'shdny' flag; do
  case "${flag}" in
    s) load_inventory_flag='false' ;;
    d) reset_disks_flag='true' ;;
    n) no_install_flag='true' ;;
    y) assume_yes_flag='true' ;;
    h) print_usage
       exit 0 ;;
    *) print_usage
       exit 1 ;;
  esac
done

## Script functions
print_banner () {
    local msg="* [ServerlessYARN INFO] $1 *"
    local edge=$(echo "$msg" | sed 's/./*/g')

    printf "${BANNER_COLOR}\n%s\n%s\n%s${RESET}\n" "$edge" "$msg" "$edge"
}

print_warning_banner () {
    local msg="! [ServerlessYARN WARNING] $1 !"
    local edge=$(echo "$msg" | sed 's/./!/g')

    printf "${WARNING_COLOR}\n%s\n%s\n%s${RESET}\n" "$edge" "$msg" "$edge" >&2
}

## Asks the user for confirmation before continuing (exits if not confirmed)
ask_confirmation () {
    if [ "$assume_yes_flag" = true ]; then
        echo "Continuing (-y flag provided)"
        return 0
    fi

    if [ ! -t 0 ]; then
        echo "No interactive terminal available to ask for confirmation, aborting (use -y to continue anyway)" >&2
        exit 1
    fi

    local answer
    read -r -p "$1 [y/N]: " answer
    case "${answer}" in
        [yY]|[yY][eE][sS]) ;;
        *) echo "Aborting"
           exit 1 ;;
    esac
}

## LXC support is outdated, so the user must explicitly confirm its use
check_container_engine ()
{
    local container_engine=$(sed -nE "s/^container_engine:[[:space:]]*['\"]?([^'\" #]+).*/\1/p" "${PROVISION_DIR}/config/config.yml")

    if [ "${container_engine}" = "lxc" ]; then
        print_warning_banner "LXC selected as container engine"
        printf "${WARNING_COLOR}%s\n%s\n%s${RESET}\n" \
            "LXC support is outdated and NOT fully supported, so it should be handled with care." \
            "Many platform features may not work as expected or may not be available at all." \
            "Apptainer is the recommended container engine (set 'container_engine: apptainer' in config/modules/01-general.yml)." >&2
        ask_confirmation "Do you want to continue with LXC anyway?"
    fi
}

## bridge and ptp network modes are intended for testing in virtual mode, so the user must explicitly confirm their use otherwise
check_network_mode ()
{
    local config_file="${PROVISION_DIR}/config/config.yml"
    local container_engine=$(sed -nE "s/^container_engine:[[:space:]]*['\"]?([^'\" #]+).*/\1/p" "${config_file}")
    local network_mode=$(sed -nE "s/^mode:[[:space:]]*['\"]?([^'\" #]+).*/\1/p" "${config_file}")
    local virtual_mode=$(sed -nE "s/^virtual_mode:[[:space:]]*['\"]?([^'\" #]+).*/\1/p" "${config_file}")

    ## Network modes only apply to Apptainer containers (CNI plugins)
    if [ "${container_engine}" != "apptainer" ]; then
        return 0
    fi

    case "${virtual_mode,,}" in
        true|yes|on|1) return 0 ;;
    esac

    if [ "${network_mode}" = "bridge" ] || [ "${network_mode}" = "ptp" ]; then
        print_warning_banner "'${network_mode}' network mode selected without virtual mode"
        printf "${WARNING_COLOR}%s\n%s\n%s${RESET}\n" \
            "The '${network_mode}' network mode is intended for testing purposes in virtual mode only." \
            "It requires routes in each host to reach containers on other hosts, which are NOT set up outside virtual mode, so containers on different hosts will not be able to communicate unless those routes are set up manually." \
            "ipvlan is the recommended network mode (set 'mode: ipvlan' in config/modules/07-containers.yml)." >&2
        ask_confirmation "Do you want to continue with '${network_mode}' anyway?"
    fi
}

install_prerequisites ()
{
    print_banner "Installing prerequisites"

    # This is useful in case we need to use a newer version of ansible installed in $HOME/.local/bin
    export PATH=$HOME/.local/bin:$PATH

    ## Install required ansible collections
    ansible-galaxy collection install ansible.posix:==1.5.0

    echo -e "\nDownloading required packages for scripts"
    pip3 install -r ${SCRIPTS_DIR}/requirements.txt

    # Install custom python utilities
    pip3 install --editable ${PROVISION_DIR}/tools/python_utils/ ## 'editable' mode allows changes to be automatically reflected without re-installing

}

check_files_to_template ()
{
    print_banner "Checking required files"

    config_modules=("${CONFIG_MODULE_LIST[@]/#/$CONFIG_MODULE_PATH/}") ## this adds the prefix '$CONFIG_MODULE_PATH/' to every item in list

    FILES_TO_TEMPLATE="$ANSIBLE_INVENTORY ${config_modules[@]}"

    for file in $FILES_TO_TEMPLATE
    do
        if [ ! -f $file ]; then
            filename=$(basename $file)
            file_directory=$(realpath $(dirname $file))
            template_file=$file_directory/template.$filename

            echo "$(realpath -s --relative-to=$PWD $file) does not exists, a copy of $(realpath -s --relative-to=$PWD $template_file) will be created instead"
            cp $template_file $file
        fi
    done
}

setup_config ()
{
    print_banner "Setting configuration"

    # Check if new parameters have been added to config templates (e.g., new update via git pull)
    for filename in "${CONFIG_MODULE_LIST[@]}"
    do
        python3 ${SCRIPTS_DIR}/config/sync_yaml_config.py --template ${CONFIG_MODULE_PATH}/template.$filename --config ${CONFIG_MODULE_PATH}/$filename
    done

    # Check if we are in a SLURM environment
    if [ ! -z ${SLURM_JOB_ID} ]
    then
        echo "Loading config from SLURM"
        python3 ${SCRIPTS_DIR}/config/load_config_from_slurm.py
    fi

    echo "Load platform configuration from modules"
    ansible-playbook ${PLAYBOOK_DIR}/load_config_playbook.yml -i $ANSIBLE_INVENTORY
    echo "Configuration loaded!"

}

load_inventory_file ()
{
    print_banner "Loading ansible inventory file"

    if [ "$reset_disks_flag" = false ]
    then
        python3 ${SCRIPTS_DIR}/config/load_inventory_from_conf.py
    else
        python3 ${SCRIPTS_DIR}/config/load_inventory_from_conf.py "reset_disks"
    fi
}

run_ansible_playbooks ()
{
    if [ "$no_install_flag" = false ]
    then
        print_banner "Installing necessary services and programs"
        ansible-playbook ${PLAYBOOK_DIR}/install_playbook.yml -i $ANSIBLE_INVENTORY
        echo "Install Done!"
    else
        print_banner "Skipping installation step, only synchronizing external dependencies"
        ansible-playbook ${PLAYBOOK_DIR}/install_playbook.yml -i $ANSIBLE_INVENTORY -t restart_services
        echo "Sync Done!"
    fi

    source /etc/environment
    # Repeat the export command in case the /etc/environment file overwrites the PATH variable
    export PATH=$HOME/.local/bin:$PATH

    print_banner "Starting containers"
    ansible-playbook ${PLAYBOOK_DIR}/start_containers_playbook.yml -i $ANSIBLE_INVENTORY
    echo "Containers started!"

    print_banner "Launching services"
    ansible-playbook ${PLAYBOOK_DIR}/launch_playbook.yml -i $ANSIBLE_INVENTORY
    echo "Launch Done!"

    print_banner "Loading applications"
    python3 ${SCRIPTS_DIR}/load_apps_from_config.py
    echo "Apps loaded!"
}

######################## Script execution ########################
install_prerequisites

check_files_to_template

setup_config

check_container_engine

check_network_mode

# Check if load inventory flag is enabled
if [ "$load_inventory_flag" = true ]
then
    load_inventory_file
fi

run_ansible_playbooks