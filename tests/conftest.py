"""Test settings: the markets are read once, when jobagent.config is imported."""
import os

os.environ.setdefault("MARKET_SHARES", "Singapore=0.6,India=0.2,Canada=0.2")
os.environ.setdefault("SIDE_MARKETS", "United States=1")
