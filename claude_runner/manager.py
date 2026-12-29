"""Owns every channel. Adding a channel here is all it takes to scale out."""
from .channel import Channel
from .config import Config


class RunnerManager:
    def __init__(self, config=None):
        self.config = config or Config()
        self.channels = {name: Channel(name, self.config) for name in self.config.channel_names()}

    def add_channel(self, name=None):
        name = self.config.add_channel(name)
        self.channels[name] = Channel(name, self.config)
        return name

    def autostart(self):
        for channel in self.channels.values():
            if channel.cfg.get("autostart"):
                channel.start()

    def start_all(self):
        for channel in self.channels.values():
            channel.start()

    def stop_all(self, kill=False, reason="stopped from dashboard"):
        for channel in self.channels.values():
            if channel.watching:
                channel.stop(reason, kill=kill)

    def join_all(self, timeout=5.0):
        for channel in self.channels.values():
            channel.join(timeout)

    def any_running_job(self):
        return any(c.current for c in self.channels.values())
