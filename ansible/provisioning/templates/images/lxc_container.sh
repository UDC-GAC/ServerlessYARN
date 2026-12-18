#!/usr/bin/env bash
## LXC base image definition (LXC counterpart of the Apptainer 'base_os' + 'base_atop' images, i.e., 'ubuntu_container.def' + 'atop_feeder.def')
## parallel_curl.sh is pushed to /usr/local/bin before running it
## This script is templated by Ansible and run as root inside a temporary builder container launched from '{{ lxc_base_image }}'
## Before running it, BDWatchdog source is pushed to {{ lxc_bdwatchdog_path }}
## The resulting container is then published as the '{{ lxc_image_alias }}' image (see tasks/containers_setup/lxd_containers_setup.yml)
## Any change to the rendered script triggers an image rebuild on the next containers startup
set -euo pipefail

export ATOP_INSTALL_DIRECTORY="/opt/atop"
export ATOP_VERSION="2.4.0"
export DEBIAN_FRONTEND=noninteractive

## Install apt dependencies
apt-get -y update

# Essential
apt-get -y install tmux git curl
apt-get install -y --no-install-recommends python3-pip
apt-get -y install build-essential make libncurses5-dev libncursesw5-dev zlib1g-dev libcap-dev

# Network
apt-get -y install net-tools iputils-ping traceroute iputils-tracepath bc dnsutils

# Other utilities
apt-get -y install nano

# Install atop from source
mkdir -p "${ATOP_INSTALL_DIRECTORY}"
git clone https://github.com/Atoptool/atop.git "${ATOP_INSTALL_DIRECTORY}"
cd "${ATOP_INSTALL_DIRECTORY}"
git checkout tags/v${ATOP_VERSION}
# Set NOPERFEVENT flag during compilation to avoid the use of perf event counters
sed -i 's/ # -DNOPERFEVENT/-DNOPERFEVENT/' "${ATOP_INSTALL_DIRECTORY}/Makefile"
make clean && make

# Move atop daemon and remove sources
mv "${ATOP_INSTALL_DIRECTORY}/atop" /usr/local/bin/
cd / && rm -rf "${ATOP_INSTALL_DIRECTORY}"

# Install MetricsFeeder
cd {{ lxc_bdwatchdog_path }}/MetricsFeeder
pip3 install -r requirements.txt

# Environment (only applied to login sessions, 'lxc exec' does not load it)
cat >> /etc/environment <<EOF
PLATFORM_SERVER_IP={{ server_ip }}
DATA_SERVER_IP={{ data_server_url }}
DATA_SERVER_PORT={{ data_server_port }}
MONGODB_PORT={{ eve_server_port | default(8000) }}
EOF

# Clean up to reduce image size
apt-get clean
rm -rf /var/lib/apt/lists/*
