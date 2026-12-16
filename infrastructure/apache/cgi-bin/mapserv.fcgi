#!/bin/sh
export MAPSERVER_CONFIG_FILE=/var/www/mapserver/mapserver.conf
exec /usr/bin/mapserv
