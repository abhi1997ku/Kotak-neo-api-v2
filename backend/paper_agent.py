"""Compatibility status for the removed BANKNIFTY paper agent."""


class PaperAgent:
    strategy_retired = True
    task = None

    def status(self):
        return {"status": "NO_STRATEGY", "strategy": None, "strategy_retired": True,
                "running": False, "fills_enabled": False, "orders_enabled": False,
                "signals": [], "trade": None,
                "message": "Paper strategy removed. Saved history remains available."}

    def start(self, client=None):
        return self.status()

    def stop(self):
        return self.status()


agent = PaperAgent()
