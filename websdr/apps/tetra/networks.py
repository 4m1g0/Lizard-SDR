"""The encryption algorithm of each network, remembered: a network says it only now and then, in some registration messages."""
from __future__ import annotations

import threading

FIELDS = ("ksg", "algorithm", "security_class", "key_number", "ksg_time")
MAX_NETWORKS = 300
AGAIN = 3600.0                                    # s: the time it was last seen is not saved more often


class Networks:
    def __init__(self, keep) -> None:
        self._keep, self._lock = keep, threading.Lock()

    def recall(self, net: dict) -> None:
        """Learns from the state of a decoder, or completes it with what is known of its network."""
        if net.get("mode") != "TMO" or net.get("mcc") is None or net.get("mnc") is None or net.get("source") == "demo":
            return                                 # in direct mode it is in every transmission
        key = f"{net['mcc']}-{net['mnc']}"
        with self._lock:
            known = self._keep.get()["networks"]
            old = known.get(key)
            if net.get("ksg") is None:
                if old:
                    net.update({k: old.get(k) for k in FIELDS if net.get(k) is None})
                return
            if old and old["ksg"] == net["ksg"] and (net["ksg_time"] or 0) - (old["ksg_time"] or 0) < AGAIN:
                return
            new = {**known, key: {k: net.get(k) for k in FIELDS}}
            if len(new) > MAX_NETWORKS:
                del new[min(new, key=lambda k: new[k]["ksg_time"] or 0)]
            self._keep.update(networks=new)
