#!/bin/sh
# Volta para a rede Wi-Fi principal quando ela reaparece.
#
# O NetworkManager escolhe a rede pela prioridade só quando vai conectar: se a
# principal cai e a Pi entra na reserva (hotspot), ela fica na reserva até
# essa cair também. Este script, chamado pelo dispenser-wifi-principal.timer,
# procura a principal e, se ela estiver ao alcance com sinal bom, troca para
# ela. Se a troca falhar, devolve a conexão anterior.
#
# Instalado em /usr/local/sbin/dispenser-wifi-principal.
# Uso: dispenser-wifi-principal [CONEXAO_PRINCIPAL] [SINAL_MINIMO_%]
PRINCIPAL=${1:-Alisson}
SINAL_MIN=${2:-40}
IF=wlan0

log() { echo "dispenser-wifi-principal: $*"; }

atual=$(nmcli -g GENERAL.CONNECTION dev show "$IF" 2>/dev/null)
[ "$atual" = "$PRINCIPAL" ] && exit 0

ssid=$(nmcli -g 802-11-wireless.ssid con show "$PRINCIPAL" 2>/dev/null)
[ -n "$ssid" ] || { log "conexão '$PRINCIPAL' não existe"; exit 1; }

# -e no: o SSID sai sem escapes; o sinal é sempre o último campo
sinal=$(nmcli -t -e no -f SSID,SIGNAL dev wifi list ifname "$IF" --rescan yes 2>/dev/null |
	awk -v s="$ssid" '{ n = split($0, c, ":"); sig = c[n]; sub(/:[^:]*$/, ""); if ($0 == s) print sig }' |
	sort -n | tail -n 1)

[ -n "$sinal" ] || exit 0
if [ "$sinal" -lt "$SINAL_MIN" ]; then
	log "'$ssid' visível com sinal $sinal% (< $SINAL_MIN%), fica em '${atual:-nenhuma}'"
	exit 0
fi

log "'$ssid' voltou (sinal $sinal%): trocando de '${atual:-nenhuma}' para '$PRINCIPAL'"
if nmcli --wait 40 con up "$PRINCIPAL" ifname "$IF" >/dev/null 2>&1; then
	log "conectado em '$PRINCIPAL'"
else
	log "falhou ao conectar em '$PRINCIPAL'"
	[ -n "$atual" ] && nmcli --wait 40 con up "$atual" ifname "$IF" >/dev/null 2>&1 &&
		log "voltou para '$atual'"
	exit 1
fi
