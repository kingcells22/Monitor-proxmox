import os
import re
import logging
import time
import threading
import requests
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Dict, List, Tuple, cast, Optional
from fastapi import FastAPI, HTTPException, Request, Form, status
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from proxmoxer import ProxmoxAPI
from apscheduler.schedulers.background import BackgroundScheduler
from auth import get_current_user, login_get, login_post, SESSION_COOKIE
from contextlib import asynccontextmanager
from dotenv import load_dotenv

# Cargar credenciales desde el archivo .env oculto
load_dotenv()

# Configuracion de logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s"
)
logger = logging.getLogger("proxmox-monitor")

# --- CONFIGURACION DE TELEGRAM ---
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")

# --- CONFIGURACION DE SERVIDORES PROXMOX ---
PROXMOX_SERVERS = [
    {
        "name": "csiceprod",
        "host": os.getenv("CSICEPROD_HOST"),
        "port": int(os.getenv("CSICEPROD_PORT")),
        "user": os.getenv("CSICEPROD_USER"),
        "password": os.getenv("CSICEPROD_PASS"),
        "verify_ssl": False
    },
    {
        "name": "dmz",
        "host": os.getenv("DMZ_HOST"),
        "port": int(os.getenv("DMZ_PORT")),
        "user": os.getenv("DMZ_USER"),
        "password": os.getenv("DMZ_PASS"),
        "verify_ssl": False
    },
    {
        "name": "aliados",
        "host": os.getenv("ALIADOS_HOST"),
        "port": int(os.getenv("ALIADOS_PORT")),
        "user": os.getenv("ALIADOS_USER"),
        "password": os.getenv("ALIADOS_PASS"),
        "verify_ssl": False
    },
    {
        "name": "master",
        "host": os.getenv("MASTER_HOST"),
        "port": int(os.getenv("MASTER_PORT")),
        "user": os.getenv("MASTER_USER"),
        "password": os.getenv("MASTER_PASS"),
        "verify_ssl": False
    },
    {
        "name": "pruebaotic",
        "host": os.getenv("PRUEBAOTIC_HOST"),
        "port": int(os.getenv("PRUEBAOTIC_PORT")),
        "user": os.getenv("PRUEBAOTIC_USER"),
        "password": os.getenv("PRUEBAOTIC_PASS"),
        "verify_ssl": False
    },
    {
        "name": "gestion",
        "host": os.getenv("GESTION_HOST"),
        "port": int(os.getenv("GESTION_PORT")),
        "user": os.getenv("GESTION_USER"),
        "password": os.getenv("GESTION_PASS"),
        "verify_ssl": False
    },
    {
        "name": "proxmoxpub",
        "host": os.getenv("PROXMOXPUB_HOST"),
        "port": int(os.getenv("PROXMOXPUB_PORT")),
        "user": os.getenv("PROXMOXPUB_USER"),
        "password": os.getenv("PROXMOXPUB_PASS"),
        "verify_ssl": False
    },
    {
        "name": "proxmoxvacon",
        "host": os.getenv("PROXMOXVACON_HOST"),
        "port": int(os.getenv("PROXMOXVACON_PORT")),
        "user": os.getenv("PROXMOXVACON_USER"),
        "password": os.getenv("PROXMOXVACON_PASS"),
        "verify_ssl": False
    },
    {
        "name": "proxmoxva",
        "host": os.getenv("PROXMOXVA_HOST"),
        "port": int(os.getenv("PROXMOXVA_PORT")),
        "user": os.getenv("PROXMOXVA_USER"),
        "password": os.getenv("PROXMOXVA_PASS"),
        "verify_ssl": False
    },
    {
        "name": "proxmoxvaes",
        "host": os.getenv("PROXMOXVAES_HOST"),
        "port": int(os.getenv("PROXMOXVAES_PORT")),
        "user": os.getenv("PROXMOXVAES_USER"),
        "password": os.getenv("PROXMOXVAES_PASS"),
        "verify_ssl": False
    },
    {
        "name": "proxmoxar",
        "host": os.getenv("PROXMOXAR_HOST"),
        "port": int(os.getenv("PROXMOXAR_PORT")),
        "user": os.getenv("PROXMOXAR_USER"),
        "password": os.getenv("PROXMOXAR_PASS"),
        "verify_ssl": False
    },
]

def get_server_config(server_name: str) -> Optional[Dict[str, Any]]:
    for server in PROXMOX_SERVERS:
        if server["name"] == server_name:
            return server
    return None

def get_proxmox(server_name: str) -> ProxmoxAPI:
    config = get_server_config(server_name)
    if not config:
        raise HTTPException(status_code=404, detail=f"Servidor '{server_name}' no encontrado")
    try:
        logger.info(f"Conectando a Proxmox: {config['host']}:{config['port']} ({server_name})")
        proxmox = ProxmoxAPI(
            config["host"],
            user=config["user"],
            password=config["password"],
            verify_ssl=config["verify_ssl"],
            port=config["port"],
            timeout=15
        )
        return proxmox
    except Exception as e:
        logger.error(f"Error conectando a Proxmox {server_name}: {e}")
        raise HTTPException(status_code=500, detail=f"Error conectando a Proxmox {server_name}: {e}")

# --- Scheduler de alertas ---
previous_status = {}
last_telegram_update_id = None
workloads_cache: Dict[str, Dict[str, Any]] = {}
workloads_lock = threading.Lock()

MAX_SEARCH_RESULTS = 15
OS_LOOKUP_RESULT_LIMIT = 5

PROXMOX_OSTYPE_LABELS = {
    "l26": "Linux (kernel 2.6+)",
    "l24": "Linux (kernel 2.4)",
    "win11": "Windows 11 / Server 2022+",
    "win10": "Windows 10 / Server 2016-2019",
    "win8": "Windows 8 / 8.1 / Server 2012",
    "win7": "Windows 7 / Server 2008 R2",
    "w2k8": "Windows Vista / Server 2008",
    "wvista": "Windows Vista",
    "wxp": "Windows XP / Server 2003",
    "w2k3": "Windows Server 2003",
    "w2k": "Windows 2000",
    "solaris": "Solaris",
    "other": "Otro / No especificado",
}

def send_telegram_alert(message: str):
    logger.info("ALERTA TELEGRAM: Preparando envio...")
    token = TELEGRAM_BOT_TOKEN
    chat_id = TELEGRAM_CHAT_ID
    if not token or not chat_id:
        logger.warning("Token o chat_id de Telegram no configurados correctamente. Mensaje no enviado.")
        return
        
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    MAX_LENGTH = 4000
    mensajes_a_enviar = []

    if len(message) <= MAX_LENGTH:
        mensajes_a_enviar.append(message)
    else:
        lineas = message.split('\n')
        mensaje_actual = ""
        for linea in lineas:
            if len(mensaje_actual) + len(linea) + 1 > MAX_LENGTH:
                mensajes_a_enviar.append(mensaje_actual)
                mensaje_actual = linea + "\n"
            else:
                mensaje_actual += linea + "\n"
        if mensaje_actual:
            mensajes_a_enviar.append(mensaje_actual)

    for i, texto in enumerate(mensajes_a_enviar):
        payload = {
            "chat_id": chat_id,
            "text": texto,
            "parse_mode": "Markdown"
        }
        try:
            resp = requests.post(url, data=payload, timeout=10)
            resp.raise_for_status()
            logger.info(f"Mensaje (Parte {i+1}/{len(mensajes_a_enviar)}) enviado a Telegram exitosamente.")
            if len(mensajes_a_enviar) > 1:
                time.sleep(1) 
        except Exception as e:
            logger.error(f"Error enviando mensaje a Telegram (Parte {i+1}): {e}")

# =====================================================================
# --- NUEVA FUNCIONALIDAD: PROCESAR COMANDOS DEL MENÚ DE TELEGRAM ---
# =====================================================================
def _sanitize_md_code(value: Any) -> str:
    """Limpia texto para mostrarlo seguro dentro de comillas invertidas Markdown."""
    text = str(value if value is not None else "-")
    return text.replace("`", "'").replace("\r", " ").replace("\n", " ").strip() or "-"


def _safe_vmid_sort_key(vmid: Any) -> int:
    try:
        return int(vmid)
    except (TypeError, ValueError):
        return 0


def get_all_lxc(
    proxmox: ProxmoxAPI,
    nodes: Optional[List[Dict[str, Any]]] = None
) -> List[Dict[str, Any]]:
    """Obtiene los contenedores LXC (CTs) de los nodos del servidor sin afectar el flujo principal."""
    cts_list: List[Dict[str, Any]] = []
    node_items = nodes if nodes is not None else get_all_nodes(proxmox)
    for node in node_items:
        node_name = node.get("node")
        if not node_name:
            continue
        try:
            cts = cast(List[Dict[str, Any]], proxmox.nodes(node_name).lxc.get())  # type: ignore
            if not isinstance(cts, list):
                continue
            for ct in cts:
                cts_list.append({
                    "server": None,
                    "type": "CT",
                    "node": node_name,
                    "vmid": ct.get("vmid"),
                    "name": ct.get("name"),
                    "status": ct.get("status"),
                })
        except Exception as ct_error:
            logger.debug(f"No se pudieron consultar CTs LXC en nodo {node_name}: {ct_error}")
    return cts_list


def _build_server_workloads(
    server_name: str,
    proxmox: ProxmoxAPI,
    nodes: List[Dict[str, Any]],
    vms: List[Dict[str, Any]]
) -> List[Dict[str, Any]]:
    """Combina VMs QEMU y contenedores LXC de un servidor en un formato uniforme de búsqueda."""
    items: List[Dict[str, Any]] = []
    for vm in vms:
        items.append({
            "server": server_name,
            "type": "VM",
            "node": vm.get("node"),
            "vmid": vm.get("vmid"),
            "name": vm.get("name"),
            "status": vm.get("status"),
        })
    for ct in get_all_lxc(proxmox, nodes=nodes):
        ct["server"] = server_name
        items.append(ct)
    return items


def _set_server_workloads_cache(server_name: str, items: List[Dict[str, Any]]) -> None:
    with workloads_lock:
        workloads_cache[server_name] = {
            "items": [dict(item) for item in items],
            "updated_at": time.time(),
        }


def _refresh_server_cache_safe(
    server_name: str,
    proxmox: ProxmoxAPI,
    nodes: List[Dict[str, Any]],
    vms: List[Dict[str, Any]]
) -> None:
    """Actualiza el caché de búsqueda sin permitir nunca que un error interrumpa monitor_events."""
    try:
        items = _build_server_workloads(server_name, proxmox, nodes, vms)
        _set_server_workloads_cache(server_name, items)
    except Exception as cache_error:
        logger.warning(f"No se pudo actualizar caché de búsqueda para {server_name}: {cache_error}")


def _get_workload_os_info(proxmox: ProxmoxAPI, item: Dict[str, Any]) -> str:
    """Obtiene el SO real (Guest Agent si aplica) o el tipo configurado en Proxmox."""
    node = item.get("node")
    vmid = item.get("vmid")
    wtype = item.get("type", "VM")
    status = item.get("status")

    if not node or vmid is None:
        return "No disponible"

    if wtype == "VM":
        if status == "running":
            try:
                agent_resp = proxmox.nodes(node).qemu(vmid).agent("get-osinfo").get()
                if isinstance(agent_resp, dict):
                    os_data = agent_resp.get("result", agent_resp)
                    if isinstance(os_data, dict):
                        pretty = os_data.get("pretty-name")
                        if pretty:
                            return str(pretty)
                        name = os_data.get("name")
                        version = os_data.get("version") or os_data.get("version-id")
                        if name and version:
                            return f"{name} {version}"
                        if name:
                            return str(name)
            except Exception as agent_err:
                logger.debug(f"Guest Agent no disponible para VM {vmid} en {node}: {agent_err}")

        try:
            cfg = proxmox.nodes(node).qemu(vmid).config.get()
            if isinstance(cfg, dict):
                ostype = cfg.get("ostype")
                if ostype:
                    label = PROXMOX_OSTYPE_LABELS.get(str(ostype))
                    return f"{label} ({ostype})" if label else str(ostype)
        except Exception as cfg_err:
            logger.debug(f"No se pudo leer config de VM {vmid} en {node}: {cfg_err}")

    elif wtype == "CT":
        try:
            cfg = proxmox.nodes(node).lxc(vmid).config.get()
            if isinstance(cfg, dict):
                ostype = cfg.get("ostype")
                if ostype:
                    return f"Linux Container ({ostype})"
            return "Linux Container (LXC)"
        except Exception as cfg_err:
            logger.debug(f"No se pudo leer config de CT {vmid} en {node}: {cfg_err}")

    return "No disponible"

def _extract_valid_ips(interfaces: Any) -> str:
    """Extrae y formatea IPs útiles (priorizando IPv4) de respuestas QEMU o LXC."""
    if not isinstance(interfaces, list):
        return ""

    ipv4_list: List[str] = []
    ipv6_list: List[str] = []
    seen: set[str] = set()

    for iface in interfaces:
        if not isinstance(iface, dict):
            continue
        iface_name = str(iface.get("name") or "").strip()
        if iface_name in ("lo", "lo0") or iface_name.lower().startswith(("loopback", "veth")):
            continue

        candidates: List[tuple[str, str]] = []

        # Formato estándar QEMU Guest Agent y LXC modernos
        for ip_info in iface.get("ip-addresses") or []:
            if not isinstance(ip_info, dict):
                continue
            addr = str(ip_info.get("ip-address") or "").split("/")[0].strip()
            addr_type = str(ip_info.get("ip-address-type") or "").lower()
            if addr:
                candidates.append((addr, addr_type))

        # Formato clásico de LXC (inet / inet6 con máscara CIDR)
        if iface.get("inet"):
            candidates.append((str(iface["inet"]).split("/")[0].strip(), "ipv4"))
        if iface.get("inet6"):
            candidates.append((str(iface["inet6"]).split("/")[0].strip(), "ipv6"))

        for addr, addr_type in candidates:
            if not addr or addr in seen:
                continue
            if addr.startswith(("127.", "169.254.", "fe80:", "::1")):
                continue
            seen.add(addr)
            label = f"{addr} ({iface_name})" if iface_name else addr
            if addr_type == "ipv4" or ("." in addr and ":" not in addr):
                ipv4_list.append(label)
            else:
                ipv6_list.append(label)

    if ipv4_list:
        return ", ".join(ipv4_list)
    if ipv6_list:
        return ", ".join(ipv6_list)
    return ""


def _get_workload_ip_info(proxmox: ProxmoxAPI, item: Dict[str, Any]) -> str:
    """Obtiene la IP asignada de una VM (QEMU Guest Agent) o CT (LXC interfaces)."""
    wtype = str(item.get("type") or "VM").strip().lower()
    is_ct = wtype in ("ct", "lxc")
    status_raw = str(item.get("status") or "").strip().lower()

    if status_raw != "running":
        return "No disponible (CT apagado)" if is_ct else "No disponible (VM apagada)"

    node_name = str(item.get("node") or "").strip()
    try:
        vmid = int(item.get("vmid"))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return "No disponible"

    if not node_name:
        return "No disponible"

    if is_ct:
        try:
            interfaces = proxmox.nodes(node_name).lxc(vmid).interfaces.get()
            ips = _extract_valid_ips(interfaces)
            return ips if ips else "Sin IP asignada en el CT"
        except Exception as e:
            logger.info(f"No se pudieron obtener interfaces LXC para CT {vmid} en {node_name}: {e}")
            return "IP no disponible en este CT o nodo Proxmox"

    try:
        response = proxmox.nodes(node_name).qemu(vmid).agent("network-get-interfaces").get()
        interfaces = response.get("result", []) if isinstance(response, dict) else response
        ips = _extract_valid_ips(interfaces)
        return ips if ips else "QEMU Guest Agent activo, sin IP asignada"
    except Exception as e:
        logger.info(f"QEMU Guest Agent no disponible para VM {vmid} en {node_name}: {e}")
        return "QEMU Guest Agent no disponible en esta máquina o nodo Proxmox"


def _fetch_server_workloads_live(
    server_name: str
) -> Tuple[Optional[ProxmoxAPI], Optional[List[Dict[str, Any]]]]:
    """Consulta en vivo las VMs y CTs de un servidor y refresca su caché."""
    try:
        proxmox = get_proxmox(server_name)
        nodes = get_all_nodes(proxmox)
        vms = get_all_vms(proxmox)
        items = _build_server_workloads(server_name, proxmox, nodes, vms)
        _set_server_workloads_cache(server_name, items)
        return proxmox, items
    except Exception as e:
        logger.warning(f"Consulta en vivo fallida para servidor {server_name} durante búsqueda: {e}")
        return None, None


def _match_items(items: List[Dict[str, Any]], needle: str) -> List[Dict[str, Any]]:
    return [
        dict(item)
        for item in items
        if needle in (item.get("name") or "").lower()
    ]


def _scan_servers_parallel(
    server_names: List[str],
    needle: str
) -> Tuple[Dict[str, ProxmoxAPI], List[Dict[str, Any]], List[str]]:
    """Escanea en paralelo los servidores indicados y retorna handles vivos, coincidencias y fallos."""
    live_handles: Dict[str, ProxmoxAPI] = {}
    matches: List[Dict[str, Any]] = []
    failed_servers: List[str] = []

    if not server_names:
        return live_handles, matches, failed_servers

    with ThreadPoolExecutor(max_workers=max(1, min(len(server_names), 6))) as executor:
        futures = {
            executor.submit(_fetch_server_workloads_live, srv): srv
            for srv in server_names
        }
        for future in as_completed(futures):
            srv = futures[future]
            proxmox, live_items = future.result()
            if proxmox is not None and live_items is not None:
                live_handles[srv] = proxmox
                for m in _match_items(live_items, needle):
                    m["from_cache"] = False
                    matches.append(m)
            else:
                failed_servers.append(srv)

    return live_handles, matches, failed_servers


def search_workloads(query: str) -> Dict[str, Any]:
    """Busca VMs/CTs por nombre (parcial, sin distinguir mayúsculas/minúsculas)."""
    query_clean = query.strip()
    needle = query_clean.lower()

    with workloads_lock:
        cache_snapshot = {
            srv: list(data.get("items", []))
            for srv, data in workloads_cache.items()
        }

    cached_matches_by_server: Dict[str, List[Dict[str, Any]]] = {}
    for srv, items in cache_snapshot.items():
        found = _match_items(items, needle)
        if found:
            cached_matches_by_server[srv] = found

    live_handles: Dict[str, ProxmoxAPI] = {}
    final_matches: List[Dict[str, Any]] = []
    unreachable_servers: List[str] = []

    if cached_matches_by_server:
        target_servers = list(cached_matches_by_server.keys())
        live_handles, final_matches, failed_servers = _scan_servers_parallel(target_servers, needle)
        for srv in failed_servers:
            unreachable_servers.append(srv)
            for m in cached_matches_by_server[srv]:
                m["from_cache"] = True
                final_matches.append(m)
    else:
        known_down = {
            s["name"]
            for s in PROXMOX_SERVERS
            if previous_status.get(f"conn_status_{s['name']}") == "down"
        }
        servers_to_scan = [
            s["name"]
            for s in PROXMOX_SERVERS
            if s["name"] not in known_down
        ]
        unreachable_servers.extend(sorted(known_down))
        live_handles, final_matches, failed_servers = _scan_servers_parallel(servers_to_scan, needle)
        unreachable_servers.extend(failed_servers)

    final_matches.sort(
        key=lambda m: (
            0 if (m.get("name") or "").lower() == needle else (
                1 if (m.get("name") or "").lower().startswith(needle) else 2
            ),
            (m.get("name") or "").lower(),
            str(m.get("server") or ""),
            str(m.get("node") or ""),
            _safe_vmid_sort_key(m.get("vmid")),
        )
    )

    total_matches = len(final_matches)
    os_checked = False
    if 1 <= total_matches <= OS_LOOKUP_RESULT_LIMIT:
        os_checked = True
        for item in final_matches:
            px = live_handles.get(str(item.get("server")))
            if px is not None:
                item["os"] = _get_workload_os_info(px, item)
                item["ip"] = _get_workload_ip_info(px, item)
            else:
                item["os"] = "No disponible (servidor sin respuesta en vivo)"
                item["ip"] = "No disponible (servidor sin respuesta en vivo)"

    return {
        "matches": final_matches[:MAX_SEARCH_RESULTS],
        "total": total_matches,
        "os_checked": os_checked,
        "unreachable_servers": sorted(set(unreachable_servers)),
    }


def _format_search_results(query: str, result: Dict[str, Any]) -> str:
    safe_query = _sanitize_md_code(query)
    matches = result.get("matches", [])
    total = result.get("total", 0)
    os_checked = result.get("os_checked", False)
    unreachable_servers = result.get("unreachable_servers", [])

    if total == 0:
        msg = f"🔍 No se encontró ninguna VM o CT que coincida con `{safe_query}`."
        if unreachable_servers:
            offline_str = ", ".join(f"`{_sanitize_md_code(s)}`" for s in unreachable_servers)
            msg += f"\n\n⚠️ Servidores sin conexión en este momento: {offline_str}"
        return msg

    etiqueta = "coincidencia" if total == 1 else "coincidencias"
    lines = [f"🔍 *Resultados para* `{safe_query}` *({total} {etiqueta}):*\n"]

    for item in matches:
        status_raw = str(item.get("status") or "desconocido")
        if status_raw == "running":
            status_icon = "🟢"
        elif status_raw == "stopped":
            status_icon = "🔴"
        else:
            status_icon = "🟡"

        wtype = _sanitize_md_code(item.get("type", "VM"))
        name = _sanitize_md_code(item.get("name"))
        server = _sanitize_md_code(item.get("server"))
        node = _sanitize_md_code(item.get("node"))
        vmid = _sanitize_md_code(item.get("vmid"))
        status = _sanitize_md_code(status_raw)

        lines.append(f"• *Tipo:* `{wtype}` | *Nombre:* `{name}`")
        lines.append(f"  *Servidor:* `{server}` | *Nodo padre:* `{node}`")
        lines.append(f"  *ID:* `{vmid}` | *Estado:* {status_icon} `{status}`")
        if os_checked and item.get("os"):
            lines.append(f"  *SO:* `{_sanitize_md_code(item.get('os'))}`")
        if os_checked and item.get("ip"):
            lines.append(f"  *IP:* `{_sanitize_md_code(item.get('ip'))}`")
        if item.get("from_cache"):
            lines.append("  _Estado tomado de caché (sin respuesta en vivo)._")
        lines.append("")

    if total > len(matches):
        lines.append(
            f"_Mostrando {len(matches)} de {total} coincidencias. Escribe un nombre más específico para ver el SO y la IP de cada una._"
        )
    elif not os_checked and total > OS_LOOKUP_RESULT_LIMIT:
        lines.append(
            f"_Escribe un nombre más específico (hasta {OS_LOOKUP_RESULT_LIMIT} resultados) para consultar también el SO y la IP._"
        )

    return "\n".join(lines).strip()


def handle_vm_search(query: str) -> None:
    """Ejecuta la búsqueda de VM/CT en segundo plano y responde en Telegram."""
    try:
        with workloads_lock:
            cache_empty = len(workloads_cache) == 0
        if cache_empty:
            send_telegram_alert(f"⏳ Buscando `{_sanitize_md_code(query)}` en los servidores Proxmox...")
        result = search_workloads(query)
        send_telegram_alert(_format_search_results(query, result))
    except Exception as e:
        logger.error(f"Error ejecutando búsqueda de VM '{query}': {e}")
        send_telegram_alert("❌ Ocurrió un error al consultar la VM. Revisa los logs del monitor.")


def _dispatch_vm_search(term: str) -> None:
    """Valida la longitud mínima de búsqueda y la lanza en un hilo sin bloquear el polling."""
    if len(term) < 2:
        send_telegram_alert("🔎 Escribe al menos 2 caracteres del nombre de la VM.")
        return
    threading.Thread(
        target=handle_vm_search,
        args=(term,),
        daemon=True
    ).start()


def poll_telegram_commands():
    """Lee silenciosamente si apretaste algún botón o escribiste un comando en Telegram"""
    global last_telegram_update_id
    token = TELEGRAM_BOT_TOKEN
    if not token or not TELEGRAM_CHAT_ID:
        return
    url = f"https://api.telegram.org/bot{token}/getUpdates"
    params = {"timeout": 3}
    if last_telegram_update_id:
        params["offset"] = last_telegram_update_id + 1

    try:
        resp = requests.get(url, params=params, timeout=5)
        if resp.status_code != 200:
            return
            
        for update in resp.json().get("result", []):
            last_telegram_update_id = update["update_id"]
            message = update.get("message") or {}
            text = (message.get("text") or "").strip()
            chat_id = str((message.get("chat") or {}).get("id"))

            if not text:
                continue

            # Solo responde a tu Chat ID por seguridad
            if chat_id == TELEGRAM_CHAT_ID:
                if text == "/listar":
                    msg = "🖥️ *Estado General de Nodos Proxmox:*\n\n"
                    for s in PROXMOX_SERVERS:
                        # Leer el estado de la memoria de tu monitor de fondo
                        estado_red = previous_status.get(f"conn_status_{s['name']}")
                        
                        if estado_red == "up":
                            status_visual = "🟢 ONLINE"
                        elif estado_red == "down":
                            status_visual = "🔴 OFFLINE"
                        else:
                            status_visual = "🟡 Esperando lectura..."
                            
                        msg += f"🔹 *{s['name'].upper()}* ➡️ {status_visual}\n"
                    
                    msg += "\n_💡 Usa el botón Menú para ver el detalle de VMs de un nodo._"
                    send_telegram_alert(msg)

                elif text.startswith("/status_"):
                    target = text.replace("/status_", "").strip()
                    if not get_server_config(target):
                        send_telegram_alert(f"⚠️ El servidor `{target}` no existe en la configuración.")
                        continue

                    send_telegram_alert(f"⏳ Consultando estado actual de `{target}`...")
                    try:
                        px = get_proxmox(target)
                        nodes = get_all_nodes(px)
                        vms = get_all_vms(px)
                        _refresh_server_cache_safe(target, px, nodes, vms)

                        summary = f"📊 *Reporte instantáneo de {target.upper()}*\n\n*Nodos:*\n"
                        for n in nodes:
                            summary += f"- `{n['node']}`: {n['status']}\n"

                        running = sum(1 for v in vms if v['status'] == 'running')
                        summary += f"\n*VMs Totales ({len(vms)}):*\n🟢 Encendidas: {running}\n🔴 Apagadas: {len(vms) - running}"
                        send_telegram_alert(summary)
                    except Exception as e:
                        send_telegram_alert(f"❌ Error al consultar `{target}`. Asegúrate de que está encendido y tiene red.")

                elif re.match(r"^/buscar(@\S+)?(\s+.*)?$", text, re.DOTALL):
                    search_term = re.sub(r"^/buscar(@\S+)?", "", text, count=1).strip()
                    if not search_term:
                        send_telegram_alert(
                            "🔎 Escribe el nombre de la VM que quieres buscar.\n"
                            "Ejemplo: `/buscar factura` o escribe directamente `factura`."
                        )
                    else:
                        _dispatch_vm_search(search_term)

                elif not text.startswith("/"):
                    _dispatch_vm_search(text)
    except Exception:
        pass # Ignoramos errores de red momentáneos para no hacer spam en los logs

def daily_report():
    report = "[REPORTE] *Reporte Diario Proxmox*\n"
    for server in PROXMOX_SERVERS:
        try:
            proxmox = get_proxmox(server["name"])
            nodes = get_all_nodes(proxmox)
            vms = get_all_vms(proxmox)
            report += f"\nServidor: {server['name']}\n"
            report += f"Nodos: {len(nodes)}\n"
            for node in nodes:
                report += f"  - Nodo: {node['node']} | Estado: {node['status']}\n"
            report += f"VMs: {len(vms)}\n"
            for vm in vms:
                report += f"  - VM: {vm['name']} (ID: {vm['vmid']}) | Estado: {vm['status']}\n"
        except Exception as e:
            report += f"[ERROR] Error obteniendo datos de {server['name']}: {e}\n"
    send_telegram_alert(report)

def monitor_events():
    global previous_status
    for server in PROXMOX_SERVERS:
        conn_key = f"conn_status_{server['name']}"
        
        try:
            proxmox = get_proxmox(server["name"])
            nodes = get_all_nodes(proxmox)
            vms = get_all_vms(proxmox)
            _refresh_server_cache_safe(server["name"], proxmox, nodes, vms)
            
            # --- LOGICA DE RECUPERACION DE RED ---
            if previous_status.get(conn_key) == "down":
                msg_recovery = f"[OK] *Conexion Restablecida*\nEl servidor `{server['name']}` vuelve a estar en linea y respondiendo."
                send_telegram_alert(msg_recovery)
            
            previous_status[conn_key] = "up"
            # -------------------------------------

            for node in nodes:
                node_id = f"{server['name']}-{node['node']}"
                status = node.get("status")
                prev = previous_status.get(node_id)
                logging.info(f"NODE {node_id}: estado anterior={prev}, estado actual={status}")
                if prev and prev != status:
                    msg = f"[ALERTA]: Nodo `{node['node']}` en `{server['name']}` cambio de estado: `{prev}` -> `{status}`"
                    send_telegram_alert(msg)
                previous_status[node_id] = status
                
            for vm in vms:
                vm_id = f"{server['name']}-{vm['node']}-{vm['vmid']}"
                status = vm.get("status")
                prev = previous_status.get(vm_id)
                logging.info(f"VM {vm_id}: estado anterior={prev}, estado actual={status}")
                if prev and prev != status:
                    msg = f"[ALERTA]: VM `{vm['name']}` (ID: {vm['vmid']}) en `{server['name']}` cambio de estado: `{prev}` -> `{status}`"
                    send_telegram_alert(msg)
                previous_status[vm_id] = status

        except Exception as e:
            error_str = str(e)
            logging.error(f"Error monitoreando {server['name']}: {error_str}")
            
            # --- LOGICA DE MENSAJE AMIGABLE Y ANTI-SPAM ---
            if previous_status.get(conn_key) != "down":
                if "No route to host" in error_str or "Max retries exceeded" in error_str or "timeout" in error_str.lower():
                    friendly_error = "Servidor inalcanzable (Falla de red, sin internet o equipo apagado)."
                elif "401" in error_str or "auth" in error_str.lower():
                    friendly_error = "Error de autenticacion (Credenciales invalidas o ticket expirado)."
                else:
                    friendly_error = "Error interno de conexion."

                msg_falla = f"[ALERTA DE CONEXION]\nNo se puede contactar al servidor `{server['name']}`.\n*Causa*: {friendly_error}"
                send_telegram_alert(msg_falla)
                
                previous_status[conn_key] = "down"
            # ----------------------------------------------

scheduler = BackgroundScheduler()

@asynccontextmanager
async def lifespan(app: FastAPI):
    try:
        scheduler.add_job(daily_report, "cron", hour=0, minute=0)
        scheduler.add_job(monitor_events, "interval", minutes=2)

        # AQUI AGREGAMOS LA NUEVA TAREA PARA LEER TUS BOTONES DE TELEGRAM:
        scheduler.add_job(poll_telegram_commands, "interval", seconds=3)

        scheduler.start()
        logger.info("Scheduler de alertas iniciado correctamente")
    except Exception as e:
        logger.error(f"Error iniciando el scheduler: {e}")
    yield
    scheduler.shutdown()
    logger.info("Scheduler detenido correctamente")

app = FastAPI(title="Monitor Proxmox Multi-Servidor", lifespan=lifespan)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
templates = Jinja2Templates(directory=os.path.join(BASE_DIR, "templates"))

def get_all_nodes(proxmox: ProxmoxAPI) -> List[Dict[str, Any]]:
    try:
        nodes = cast(List[Dict[str, Any]], proxmox.nodes.get())  # type: ignore
        if not isinstance(nodes, list):
            logger.warning("La respuesta no es una lista, retornando vacio.")
            nodes = []
        return nodes
    except Exception as e:
        logger.error(f"Error obteniendo nodos: {e}")
        raise HTTPException(status_code=500, detail=f"Error obteniendo nodos: {e}")

def get_all_vms(proxmox: ProxmoxAPI) -> List[Dict[str, Any]]:
    vms_list: List[Dict[str, Any]] = []
    nodes = get_all_nodes(proxmox)
    for node in nodes:
        node_name = node.get("node")
        try:
            vms = cast(List[Dict[str, Any]], proxmox.nodes(node_name).qemu.get())  # type: ignore
            if not isinstance(vms, list):
                logger.warning(f"La respuesta de qemu.get() no es lista, se ignora.")
                vms = []
            for vm in vms:
                vms_list.append({
                    "node": node_name,
                    "vmid": vm.get("vmid"),
                    "name": vm.get("name"),
                    "status": vm.get("status"),
                    "cpu": vm.get("cpu", 0),
                    "maxmem": vm.get("maxmem", 0),
                    "mem": vm.get("mem", 0),
                })
        except Exception as node_error:
            logger.warning(f"Error obteniendo VMs del nodo {node_name}: {node_error}")
    return vms_list

def get_vm_ip_addresses(proxmox: ProxmoxAPI, node_name: str, vmid: int, vm_status: str) -> str:
    """Consulta las IPs asignadas vía QEMU Guest Agent con manejo seguro de errores."""
    if vm_status != "running":
        return "QEMU Guest Agent no disponible (VM apagada)"

    try:
        response = proxmox.nodes(node_name).qemu(vmid).agent("network-get-interfaces").get()
        interfaces = response.get("result", []) if isinstance(response, dict) else []

        ipv4_list: List[str] = []
        ipv6_list: List[str] = []

        for iface in interfaces:
            iface_name = str(iface.get("name", ""))
            if iface_name in ("lo", "lo0") or iface_name.lower().startswith(("loopback", "veth")):
                continue

            for ip_info in iface.get("ip-addresses", []):
                ip_addr = str(ip_info.get("ip-address", ""))
                ip_type = ip_info.get("ip-address-type", "")

                if not ip_addr or ip_addr.startswith(("127.", "169.254.", "fe80:", "::1")):
                    continue

                if ip_type == "ipv4":
                    ipv4_list.append(f"{ip_addr} ({iface_name})")
                elif ip_type == "ipv6":
                    ipv6_list.append(f"{ip_addr} ({iface_name})")

        if ipv4_list:
            return ", ".join(ipv4_list)
        if ipv6_list:
            return ", ".join(ipv6_list)
        return "QEMU Guest Agent activo, pero sin IP asignada"

    except Exception as e:
        logger.info(f"QEMU Guest Agent no disponible para VM {vmid} en {node_name}: {e}")
        return "QEMU Guest Agent no disponible en esta máquina o nodo Proxmox"

@app.get("/login", response_class=HTMLResponse)
async def login_form(request: Request):
    return await login_get(request, templates)

@app.post("/login", response_class=HTMLResponse)
async def login_submit(request: Request, username: str = Form(...), password: str = Form(...)):
    return await login_post(request, templates, username, password)

@app.get("/logout")
async def logout(request: Request):
    response = RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    response.delete_cookie(SESSION_COOKIE)
    return response

@app.get("/", response_class=HTMLResponse)
async def root(request: Request):
    user = get_current_user(request)
    if user:
        return RedirectResponse(url="/servers", status_code=status.HTTP_303_SEE_OTHER)
    return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)

@app.get("/servers", response_class=HTMLResponse)
async def servers_list(request: Request):
    user = get_current_user(request)
    if not user:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    servers = [{"name": s["name"]} for s in PROXMOX_SERVERS]
    return templates.TemplateResponse("servers.html", {
        "request": request,
        "servers": servers,
        "user": user
    })

@app.get("/servers/{server_name}", response_class=HTMLResponse)
async def server_vms(request: Request, server_name: str):
    user = get_current_user(request)
    if not user:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    config = get_server_config(server_name)
    if not config:
        return templates.TemplateResponse("servers.html", {
            "request": request,
            "servers": [{"name": s["name"]} for s in PROXMOX_SERVERS],
            "user": user,
            "error": f"Servidor '{server_name}' no encontrado"
        })
    try:
        proxmox = get_proxmox(server_name)
        nodes = get_all_nodes(proxmox)
        vms_list = get_all_vms(proxmox)
        return templates.TemplateResponse("server_vms.html", {
            "request": request,
            "server": config,
            "nodes": nodes,
            "vms": vms_list,
            "user": user
        })
    except Exception as e:
        logger.error(f"Error generando vista para {server_name}: {e}")
        return templates.TemplateResponse("server_vms.html", {
            "request": request,
            "server": config,
            "nodes": [],
            "vms": [],
            "error": f"Error generando vista de VMs: {e}",
            "user": user
        })
