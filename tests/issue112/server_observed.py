#!/usr/bin/env python3
"""Original entry point; passive probes only: ephemeral port and SIGUSR1 stacks."""
import faulthandler, json, os, signal, sys
from pathlib import Path
sys.path.insert(0,sys.argv.pop(1))
from ctxproxy import server
Original = server.ThreadingHTTPServer
class Observed(Original):
    def __init__(self,*a,**kw):
        super().__init__(*a,**kw)
        Path(os.environ['PORT_FILE']).write_text(json.dumps(self.server_address))
server.ThreadingHTTPServer = Observed
faulthandler.register(signal.SIGUSR1, all_threads=True)
server.main()
