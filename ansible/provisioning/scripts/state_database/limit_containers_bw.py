#!/usr/bin/python
import sys
import yaml
import requests
import json
import time
import src.StateDatabase.couchdb as couchDB
from src.MyUtils.MyUtils import generate_request

cap_bw = 0.10 # 10% of max bw

# usage example: limit_containers_bw.py host0,host1 config/config.yml

def main(hosts_str, config_file):

    hosts = hosts_str.split(',')
    with open(config_file, "r") as f:
        config = yaml.load(f, Loader=yaml.FullLoader)

    orchestrator_url = "http://{0}:{1}".format(config['server_ip'],config['orchestrator_port'])
    session = requests.Session()
    couchdb_handler = couchDB.CouchDBServer()

    ## Get all structures
    structures_url = "{0}/structure/".format(orchestrator_url)
    response = session.get(structures_url)
    requested_data = json.loads(response.content)

    host_list = {}
    for structure in requested_data:
        if structure['subtype'] == 'host' and structure['name'] in hosts:
            host_list[structure['name']] = structure
            host_list[structure['name']]['containers'] = []

    for structure in requested_data:
        if structure['subtype'] == 'container' and structure['host'] in host_list:
            host_list[structure['host']]['containers'].append(structure)

    final_requests = list()

    for host in host_list:
        host_info = host_list[host]
        max_read  = host_info['resources']['disks']['lvm']['max_read']
        max_write = host_info['resources']['disks']['lvm']['max_write']

        host_limited_read  = max_read * cap_bw
        host_limited_write = max_write * cap_bw

        if len(host_info['containers']) > 0:
            containers_limited_read  = host_limited_read  / len(host_info['containers'])
            containers_limited_write = host_limited_write / len(host_info['containers'])

        for container in host_info['containers']:
            read_to_escale  = max(containers_limited_read,  container['resources']['disk_read']['min'])  - container['resources']['disk_read']['current']
            write_to_escale = max(containers_limited_write, container['resources']['disk_write']['min']) - container['resources']['disk_write']['current']

            if read_to_escale < 0:
                request = generate_request(container, read_to_escale, "disk_read")
                final_requests.append(request)

            if write_to_escale < 0:
                request = generate_request(container, write_to_escale, "disk_write")
                final_requests.append(request)

    ## Get Scaler polling frequency from service config
    scaler_url = "{0}/service/scaler".format(orchestrator_url)
    scaler_response = session.get(scaler_url)
    scaler_data = json.loads(scaler_response.content)
    SCALER_POLLING_FREQ = scaler_data.get('config', {}).get('POLLING_FREQUENCY', 5)
    time.sleep(SCALER_POLLING_FREQ) # wait SCALER POLLING FREQUENCY to avoid mixing this requests with older requests from other services

    print("FINAL REQUESTS ARE:")
    for r in final_requests:
        print(r)
        couchdb_handler.add_request(r)

if __name__ == "__main__":

    if (len(sys.argv) > 2):
        hosts_str = sys.argv[1]
        config_file = sys.argv[2]
        main(hosts_str, config_file)
    else:
        raise TypeError(f"Error: 2 arguments were expected, but {len(sys.argv) - 1} were received.\n"
                        f"Usage: python {sys.argv[0]} <host list> <yaml file>")
