"""查询指定 VMOS 主机的实时清单并更新本地快照。"""
import argparse
from datetime import datetime

import requests

from 创建云机 import ROOT, build_live_inventory, host_directory
from check_vmos_connection import API_PATHS, build_mapping, get_vmos_data, read_json
from text_import_common import write_json_files


def refresh(host_ip):
    profile = host_directory(host_ip)
    config = read_json(profile / "config.json")
    vmos = config.get("vmos") if isinstance(config, dict) else None
    if not isinstance(vmos, dict) or vmos.get("host_ip") != host_ip:
        raise ValueError("主机配置中的 VMOS 地址与 --host 不一致")
    port = vmos.get("port")
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("主机配置中的 VMOS 端口无效")

    host = f"http://{host_ip}:{port}"
    with requests.Session() as session:
        session.trust_env = False
        instances = get_vmos_data(session, host, API_PATHS["instances"], timeout=10)

    directory = ROOT / "数据" / host_ip
    mapping_path = directory / "device_mapping.json"
    inventory_path = directory / "device_inventory.json"
    timestamp = datetime.now().astimezone().isoformat(timespec="seconds")
    mapping = build_mapping(mapping_path, instances, host, timestamp)
    inventory = build_live_inventory(host_ip, instances, timestamp)
    write_json_files({mapping_path: mapping, inventory_path: inventory})
    return mapping_path, inventory_path, len(instances), len(mapping["devices"]) - len(instances)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", required=True, help="VMOS 主机 IPv4 地址")
    args = parser.parse_args(argv)
    try:
        path, inventory, current, missing = refresh(args.host)
    except requests.RequestException as error:
        parser.exit(1, f"查询 VMOS 云机清单失败：{type(error).__name__}\n")
    except (OSError, ValueError) as error:
        parser.exit(1, f"更新云机快照失败：{error}\n")
    print(f"云机快照已更新：{args.host} 当前 {current} 台，历史未返回 {missing} 台。")
    print(f"设备映射：{path}\n实时清单：{inventory}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
