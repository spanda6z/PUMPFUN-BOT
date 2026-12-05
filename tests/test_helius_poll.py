import asyncio

from helius_poll import poll_helius_once


class Response:
    def __init__(self, payload):
        self.payload = payload
    def raise_for_status(self):
        return None
    def json(self):
        return self.payload


class Pool:
    def __init__(self):
        self.cursor = None
        self.saved = []

    def acquire(self):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    def transaction(self):
        return self
    async def fetch(self, query, *args):
        return [{"tracked_mint": "mintA"}]
    async def fetchval(self, query, *args):
        return self.cursor
    async def execute(self, query, *args):
        self.cursor = args[1]
        self.saved.append(args)


class Client:
    def __init__(self, signatures):
        self.signatures = signatures
        self.posts = []
    async def post(self, url, params=None, json=None):
        self.posts.append((url, params, json))
        if json.get("method") == "getSignaturesForAddress":
            return Response({"result": [
                {"signature": sig, "err": None} for sig in self.signatures
            ]})
        return Response([])


def test_first_poll_sets_baseline_without_parsing(monkeypatch):
    monkeypatch.setenv("HELIUS_API_KEY", "test-key")
    pool = Pool()
    client = Client(["sig-old"])
    assert asyncio.run(poll_helius_once(pool, client)) == 0
    assert pool.cursor == "sig-old"
    assert len(client.posts) == 1


def test_new_signatures_are_batched_for_enhanced_parsing(monkeypatch):
    monkeypatch.setenv("HELIUS_API_KEY", "test-key")
    pool = Pool()
    pool.cursor = "sig-old"
    client = Client(["sig-new", "sig-old"])
    assert asyncio.run(poll_helius_once(pool, client)) == 1
    assert pool.cursor == "sig-new"
    assert len(client.posts) == 2
    parse_call = client.posts[1]
    assert parse_call[2] == {"transactions": ["sig-new"]}
    assert "api-key" in parse_call[1]


def test_missing_helius_key_is_explicit_noop(monkeypatch, caplog):
    monkeypatch.delenv("HELIUS_API_KEY", raising=False)
    pool = Pool()
    client = Client([])
    with caplog.at_level("ERROR", logger="helius_poll"):
        assert asyncio.run(poll_helius_once(pool, client)) == 0
    assert client.posts == []
    assert "buy monitoring is DISABLED" in caplog.text
