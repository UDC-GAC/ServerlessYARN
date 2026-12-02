#!/usr/bin/python
import sys
import yaml
import requests
import json
from serverlessyarn_utils.web_utils import web_request
from serverlessyarn_utils.manage_inventory import AnsibleYamlInventory

# usage example: add_disks_to_hosts.py {"host0":{"disk_1":{"path":"$HOME/disk1"}}} config/config.yml

if __name__ == "__main__":

    if (len(sys.argv) > 2):
        new_disks = json.loads(sys.argv[1].replace('\'','"'))
        with open(sys.argv[2], "r") as f:
            config = yaml.load(f, Loader=yaml.FullLoader)

        orchestrator_url = "http://{0}:{1}".format(config['server_ip'],config['orchestrator_port'])

        session = requests.Session()

        ## Load ansible inventory to get disks BW
        inventory = AnsibleYamlInventory()
        hostnames = inventory.get_node_hostnames()

        ## Update hosts
        for host in hostnames:

            if host not in new_disks: continue
            disks = inventory.get_disks(host)

            full_url = "{0}/structure/host/{1}/disks".format(orchestrator_url, host)

            put_field_data = {}
            put_field_data['resources'] = {}
            put_field_data['resources']['disks'] = []

            for disk in disks:

                if disk not in new_disks[host]: continue

                new_disk = {}
                new_disk['name'] = disk
                new_disk['path'] = disks[disk]['path']
                new_disk['max_read']  = disks[disk]['read_bw']
                new_disk['free_read'] = disks[disk]['read_bw']
                new_disk['max_write']  = disks[disk]['write_bw']
                new_disk['free_write'] = disks[disk]['write_bw']
                new_disk['load'] = 0

                ## Disks are differentiated by their measured bandwidth; 'type' only identifies the managed LVM
                new_disk['type'] = "LVM" if "lvm" in disk else "regular"

                put_field_data['resources']["disks"].append(new_disk)

            error_message = "Error adding disks {0} to host '{1}'".format(new_disks[host], host)
            error, _ = web_request(full_url, "put", error_message, put_field_data, session=session)

            if error: raise Exception(error)
