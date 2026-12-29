"""The container part against a fake Docker API and a fake Bot API. Needs the zstd program."""

import http.server
import json
import logging
import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.parse
import urllib.request

from image_keeper import __version__
from image_keeper.config import load
from image_keeper.keeper import Keeper, compose_files, copy_name, images_in, lookup_name
from image_keeper.notify import Notifier
from image_keeper.docker import Api
from image_keeper.web import serve

# The warnings the service logs on purpose here would look like real errors in the output of the image build.
logging.getLogger("image-keeper").addHandler(logging.NullHandler())


class FakeDocker:
    """GET /images/json, /containers/json?all=1 and /images/{name}/get, like the Docker Engine API."""

    def __init__(self):
        self.images = {}          # tag -> id
        self.containers = []      # the "Image" field of each container
        self.exports = []         # names asked for
        self.fail_export = 0      # HTTP code to answer exports with, 0 = normal
        self.down = False
        fake = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                if fake.down:
                    self.send_response(503)
                    self.end_headers()
                    return
                path = urllib.parse.unquote(self.path)
                if path == "/containers/json?all=1":
                    body = json.dumps([{"Id": str(n), "Image": i} for n, i in enumerate(fake.containers)]).encode()
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if path == "/images/json":
                    by_id = {}
                    for tag, image_id in fake.images.items():
                        by_id.setdefault(image_id, []).append(tag)
                    body = json.dumps([{"Id": "sha256:" + i, "RepoTags": t} for i, t in by_id.items()]).encode()
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                # Plain string checks instead of a regex: no backtracking on long paths (CodeQL py/polynomial-redos).
                prefix, suffix = "/images/", "/get"
                if path.startswith(prefix) and path.endswith(suffix) and len(path) > len(prefix) + len(suffix):
                    name = path[len(prefix):-len(suffix)]
                    fake.exports.append(name)
                    if fake.fail_export or name not in fake.images:
                        self.send_response(fake.fail_export or 404)
                        self.end_headers()
                        return
                    body = f"ARCHIVE {name} {fake.images[name]}\n".encode() * 1000
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(404)
                self.end_headers()

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class FakeTelegram:
    def __init__(self):
        self.messages = []        # (loud, text)
        self.down = False
        fake = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length", 0))).decode()
                if fake.down:
                    self.send_response(502)
                    self.end_headers()
                    return
                form = urllib.parse.parse_qs(body)
                fake.messages.append((form.get("disable_notification", ["true"])[0] == "false",
                                      form.get("text", [""])[0]))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"ok":true}')

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def texts(self):
        return "\n".join(t for _, t in self.messages)

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.keep = os.path.join(self.tmp, "keep")
        self.stacks = os.path.join(self.tmp, "stacks")
        os.makedirs(self.stacks)
        self.docker = FakeDocker()
        self.tg = FakeTelegram()
        self.env = {
            "KEEP_DIR": self.keep, "COMPOSE_DIR": self.stacks, "DOCKER_API": self.docker.url,
            "TG_BOT_TOKEN": "1:test", "TG_CHAT_ID": "1", "TG_API_URL": self.tg.url,
            "HOST_LABEL": "test-host", "MIN_FREE_MB": "0", "API_ALERT_MINUTES": "0",
        }
        self.now = time.time()
        self.make()

    def tearDown(self):
        self.docker.close()
        self.tg.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def make(self, **extra):
        env = dict(self.env)
        env.update({k: str(v) for k, v in extra.items()})
        self.cfg = load(env)
        self.notifier = Notifier(self.cfg, clock=lambda: self.now)
        self.keeper = Keeper(self.cfg, Api(self.cfg.api_url, timeout=5), self.notifier, clock=lambda: self.now)

    def unit(self, name, image, file="compose.yaml"):
        """A compose project <name> with one service that uses <image>."""
        path = os.path.join(self.stacks, name, file)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(f"services:\n  app:\n    image: {image}\n    restart: unless-stopped\n")

    def drop(self, name):
        shutil.rmtree(os.path.join(self.stacks, name))

    def copy(self, image):
        return os.path.join(self.keep, copy_name(image))

    def copy_id(self, image):
        with open(self.copy(image) + ".id", encoding="utf-8") as f:
            return f.read().strip()


class TestParsing(unittest.TestCase):
    def test_names(self):
        self.assertEqual(copy_name("localhost/web-app:1.2.0"), "localhost_web-app_1.2.0")
        self.assertEqual(lookup_name("localhost/web"), "localhost/web:latest")
        self.assertEqual(lookup_name("localhost/web:2"), "localhost/web:2")
        self.assertEqual(lookup_name("registry:5000/web"), "registry:5000/web:latest")
        self.assertEqual(lookup_name("docker.io/library/app:2"), "app:2")
        self.assertEqual(lookup_name("docker.io/me/app"), "me/app:latest")
        self.assertEqual(lookup_name("localhost/web@sha256:abc"), "localhost/web@sha256:abc")

    def test_image_lines_of_compose_files(self):
        tmp = tempfile.mkdtemp()
        try:
            path = os.path.join(tmp, "compose.yaml")
            with open(path, "w", encoding="utf-8") as f:
                f.write("services:\n"
                        "  a:\n    image: localhost/a:1   # a comment\n"
                        "  b:\n    image: \"localhost/b:2\"\n"
                        "  c:\n    image: 'localhost/c'\n"
                        "  d:\n    image: ${REGISTRY}/d:1\n"
                        "  e:\n    image: localhost/e:${TAG:-1}\n"
                        "  f:\n    build: .\n    # image: localhost/commented:1\n"
                        "  g:\n    image:   localhost/g:3\n")
            self.assertEqual(images_in(path), ["localhost/a:1", "localhost/b:2", "localhost/c", "localhost/g:3"])
        finally:
            shutil.rmtree(tmp)

    def test_compose_file_names_and_depth(self):
        tmp = tempfile.mkdtemp()
        try:
            names = ["compose.yaml", "a/docker-compose.yml", "a/compose.override.yaml", "a/b/compose.prod.yml",
                     "a/b/c/compose.yaml", "a/b/c/d/compose.yaml", ".hidden/compose.yaml",
                     "a/node_modules/compose.yaml", "a/notcompose.yaml", "a/compose.yaml.bak"]
            for name in names:
                os.makedirs(os.path.dirname(os.path.join(tmp, name)) or tmp, exist_ok=True)
                open(os.path.join(tmp, name), "w").close()
            found = sorted(os.path.relpath(p, tmp) for p in compose_files(tmp))
            self.assertEqual(found, ["a/b/c/compose.yaml", "a/b/compose.prod.yml", "a/compose.override.yaml",
                                     "a/docker-compose.yml", "compose.yaml"])
        finally:
            shutil.rmtree(tmp)

    def test_config_quotes_and_bad_values(self):
        cfg = load({"HOST_LABEL": "'my host'", "POLL_SECONDS": "x", "KEEP_REGEX": "(", "UI_LANG": "RU"})
        self.assertEqual(cfg.host_label, "my host")
        self.assertEqual(cfg.poll_seconds, 60)
        self.assertEqual(cfg.keep_regex.pattern, "^localhost/")
        self.assertEqual(cfg.lang, "ru")


class TestSave(Base):
    def test_copies_only_local_images_from_compose_files_containers_and_keep_images(self):
        self.make(KEEP_IMAGES="localhost/tool:1, localhost/gone:1")
        self.docker.images = {"localhost/web:1": "w1", "nginx:1": "n1", "localhost/deep:1": "d1",
                              "localhost/plain:latest": "p1", "localhost/run:2": "r1", "localhost/tool:1": "t1",
                              "localhost/hidden:1": "h1"}
        self.docker.containers = ["localhost/run:2", "nginx:1", "sha256:" + "c" * 64]
        self.unit("web", "localhost/web:1")
        self.unit("proxy", "docker.io/library/nginx:1")
        self.unit("group/deep", "localhost/deep:1", "docker-compose.yml")
        self.unit("plain", "localhost/plain", "compose.override.yaml")
        self.unit(".hidden", "localhost/hidden:1")
        self.assertTrue(self.keeper.run_once())
        for image in ("localhost/web:1", "localhost/deep:1", "localhost/plain:latest", "localhost/run:2",
                      "localhost/tool:1"):
            self.assertTrue(os.path.isfile(self.copy(image) + ".tar.zst"), image)
            with open(self.copy(image) + ".name", encoding="utf-8") as f:
                self.assertEqual(f.read().strip(), image)
        self.assertFalse(os.path.exists(self.copy("nginx:1") + ".tar.zst"))
        self.assertFalse(os.path.exists(self.copy("localhost/hidden:1") + ".tar.zst"))
        self.assertEqual(self.copy_id("localhost/web:1"), "w1")
        # localhost/gone:1 is in KEEP_IMAGES but there is no such image and no copy: one warning
        self.assertEqual(len(self.tg.messages), 1)
        self.assertIn("localhost/gone:1 is needed", self.tg.texts())
        # the copy is the exported archive, compressed with zstd
        raw = subprocess.run(["zstd", "-dc", self.copy("localhost/web:1") + ".tar.zst"], capture_output=True, check=True).stdout
        self.assertEqual(raw, b"ARCHIVE localhost/web:1 w1\n" * 1000)

    def test_images_pinned_by_digest_are_left_alone(self):
        self.docker.images = {"localhost/web:1": "w1"}
        self.unit("web", "localhost/web:1")
        self.unit("pinned", "localhost/web@sha256:" + "a" * 64)
        self.assertTrue(self.keeper.run_once())
        self.assertEqual(sorted(self.keeper.images), ["localhost/web:1"])
        self.assertEqual(self.tg.messages, [])

    def test_two_images_with_one_copy_name(self):
        self.docker.images = {"localhost/a/b:1": "ab", "localhost/a_b:1": "a_b"}
        self.unit("one", "localhost/a/b:1")
        self.unit("two", "localhost/a_b:1")
        self.keeper.run_once()
        self.keeper.run_once()
        self.assertEqual(self.copy_id("localhost/a/b:1"), "ab")      # the first one keeps the file
        self.assertEqual(self.docker.exports, ["localhost/a/b:1"])   # and the other does not overwrite it
        self.assertFalse(self.keeper.images["localhost/a_b:1"]["up_to_date"])
        self.assertEqual(len(self.tg.messages), 1)
        self.assertIn("would share one copy file", self.tg.texts())
        self.drop("two")
        self.keeper.run_once()
        self.assertIn("belongs to one image again", self.tg.messages[-1][1])

    def test_only_changed_images_are_saved_again(self):
        self.docker.images = {"localhost/web:1": "w1"}
        self.unit("web", "localhost/web:1")
        self.keeper.run_once()
        self.keeper.run_once()
        self.assertEqual(self.docker.exports, ["localhost/web:1"])
        self.docker.images = {"localhost/web:1": "w2"}
        self.keeper.run_once()
        self.assertEqual(len(self.docker.exports), 2)
        self.assertEqual(self.copy_id("localhost/web:1"), "w2")

    def test_copies_that_are_up_to_date_are_not_saved_again_after_a_restart(self):
        os.makedirs(self.keep)
        with open(self.copy("localhost/web:1") + ".tar.zst", "wb") as f:
            f.write(b"old")
        with open(self.copy("localhost/web:1") + ".id", "w", encoding="utf-8") as f:
            f.write("w1\n")
        self.docker.images = {"localhost/web:1": "w1"}
        self.unit("web", "localhost/web:1")
        self.keeper.run_once()
        self.assertEqual(self.docker.exports, [])

    def test_failed_save_alerts_once_then_all_clear(self):
        self.docker.images = {"localhost/web:1": "w1"}
        self.unit("web", "localhost/web:1")
        self.docker.fail_export = 500
        self.keeper.run_once()
        self.keeper.run_once()
        self.assertEqual(len(self.tg.messages), 1)
        loud, text = self.tg.messages[0]
        self.assertTrue(loud)
        self.assertIn("⚠️ Could not save a copy of localhost/web:1", text)
        self.assertIn("test-host · image-keeper-dockerd", text)
        self.assertFalse(os.path.exists(self.copy("localhost/web:1") + ".tar.zst"))
        self.assertEqual([p for p in os.listdir(self.keep) if ".tmp" in p], [])
        self.docker.fail_export = 0
        self.keeper.run_once()
        self.assertIn("✅ The copy of localhost/web:1 is saved again", self.tg.texts())
        self.assertFalse(self.tg.messages[-1][0])

    def test_alert_is_repeated_after_alert_repeat_hours(self):
        self.make(ALERT_REPEAT_HOURS=1)
        self.docker.images = {"localhost/web:1": "w1"}
        self.unit("web", "localhost/web:1")
        self.docker.fail_export = 500
        self.keeper.run_once()
        self.now += 1800
        self.keeper.run_once()
        self.now += 1801
        self.keeper.run_once()
        self.assertEqual(self.tg.texts().count("Could not save"), 2)

    def test_lost_image_without_copy(self):
        self.unit("lost", "localhost/lost:1")
        self.keeper.run_once()
        self.keeper.run_once()
        self.assertEqual(self.tg.texts().count("localhost/lost:1 is needed"), 1)
        self.docker.images = {"localhost/lost:1": "l1"}
        self.keeper.run_once()
        self.assertIn("✅ localhost/lost:1 is back", self.tg.texts())

    def test_missing_image_with_a_copy_is_fine(self):
        self.docker.images = {"localhost/web:1": "w1"}
        self.unit("web", "localhost/web:1")
        self.keeper.run_once()
        self.docker.images = {}
        self.keeper.run_once()
        self.assertEqual(self.tg.messages, [])
        self.assertIn('image_keeper_image_protected{image="localhost/web:1"} 1', self.keeper.metrics(__version__))
        self.assertIn('image_keeper_image_present{image="localhost/web:1"} 0', self.keeper.metrics(__version__))

    def test_low_disk_space(self):
        self.make(MIN_FREE_MB=10**9)
        self.docker.images = {"localhost/web:1": "w1"}
        self.unit("web", "localhost/web:1")
        self.keeper.run_once()
        self.keeper.run_once()
        self.assertEqual(self.docker.exports, [])
        self.assertEqual(self.tg.texts().count("⚠️ Low disk space"), 1)
        self.make(MIN_FREE_MB=1)
        self.keeper.run_once()
        self.assertIn("✅ There is disk space again", self.tg.texts())
        self.assertEqual(self.copy_id("localhost/web:1"), "w1")

    def test_old_copies_go_but_not_when_no_image_is_needed_at_all(self):
        self.docker.images = {"localhost/web:1": "w1", "localhost/api:1": "a1"}
        self.unit("web", "localhost/web:1")
        self.unit("api", "localhost/api:1")
        self.keeper.run_once()
        self.drop("api")
        self.keeper.run_once()
        self.assertFalse(os.path.exists(self.copy("localhost/api:1") + ".tar.zst"))
        self.assertFalse(os.path.exists(self.copy("localhost/api:1") + ".id"))
        self.assertFalse(os.path.exists(self.copy("localhost/api:1") + ".name"))
        self.drop("web")
        self.keeper.run_once()
        self.assertTrue(os.path.exists(self.copy("localhost/web:1") + ".tar.zst"))

    def test_old_copies_are_kept_when_a_compose_file_cannot_be_read(self):
        self.docker.images = {"localhost/web:1": "w1", "localhost/api:1": "a1"}
        self.unit("web", "localhost/web:1")
        self.unit("api", "localhost/api:1")
        self.keeper.run_once()
        # the api compose file is still there but unreadable (a broken link here; a folder being
        # rewritten or a mount hiccup looks the same): its image must not count as "not needed"
        path = os.path.join(self.stacks, "api", "compose.yaml")
        os.remove(path)
        os.symlink(os.path.join(self.tmp, "gone"), path)
        self.keeper.run_once()
        self.assertTrue(os.path.exists(self.copy("localhost/api:1") + ".tar.zst"))
        self.assertTrue(os.path.exists(self.copy("localhost/api:1") + ".id"))
        self.assertTrue(os.path.exists(self.copy("localhost/api:1") + ".name"))
        # once every compose file reads again, a really unneeded copy goes as before
        self.drop("api")
        self.keeper.run_once()
        self.assertFalse(os.path.exists(self.copy("localhost/api:1") + ".tar.zst"))

    def test_leftovers_of_a_killed_run_are_removed(self):
        os.makedirs(self.keep)
        leftover = self.copy("localhost/web:1") + ".tmp.tar.zst"
        with open(leftover, "w", encoding="utf-8") as f:
            f.write("half")
        self.keeper.run_once()
        self.assertFalse(os.path.exists(leftover))


class TestApiAndTelegram(Base):
    def test_api_down_alert_and_health(self):
        self.docker.images = {"localhost/web:1": "w1"}
        self.unit("web", "localhost/web:1")
        self.assertFalse(self.keeper.healthy())
        self.keeper.run_once()
        self.assertTrue(self.keeper.healthy())
        self.docker.down = True
        self.assertFalse(self.keeper.run_once())
        self.assertFalse(self.keeper.healthy())
        self.assertIn("⚠️ image-keeper can't read the list of images", self.tg.texts())
        self.keeper.run_once()
        self.assertEqual(self.tg.texts().count("can't read the list of images"), 1)
        self.docker.down = False
        self.keeper.run_once()
        self.assertTrue(self.keeper.healthy())
        self.assertIn("✅ image-keeper reads the list of images again", self.tg.texts())

    def test_api_alert_waits_for_api_alert_minutes(self):
        self.make(API_ALERT_MINUTES=10)
        self.docker.down = True
        self.keeper.run_once()
        self.now += 300
        self.keeper.run_once()
        self.assertEqual(self.tg.messages, [])
        self.now += 301
        self.keeper.run_once()
        self.assertIn("can't read the list of images", self.tg.texts())

    def test_health_turns_bad_when_the_loop_is_stuck(self):
        self.keeper.run_once()
        self.assertTrue(self.keeper.healthy())
        self.now += self.cfg.poll_seconds * 3 + 61
        self.assertFalse(self.keeper.healthy())

    def test_outbox_waits_for_telegram_and_takes_messages_of_the_host_script(self):
        self.tg.down = True
        self.unit("lost", "localhost/lost:1")
        self.keeper.run_once()
        self.assertEqual(self.notifier.waiting(), 1)
        os.makedirs(os.path.join(self.keep, ".outbox"), exist_ok=True)
        with open(os.path.join(self.keep, ".outbox", "1000000000000000000-1.msg"), "w", encoding="utf-8") as f:
            f.write("1\n♻️ web: from the host script")
        self.tg.down = False
        self.keeper.run_once()
        self.assertEqual(self.notifier.waiting(), 0)
        texts = [t for _, t in self.tg.messages]
        self.assertEqual(texts[0], "♻️ web: from the host script")    # the older file goes first
        self.assertIn("⏳", texts[1])
        self.assertIn("localhost/lost:1 is needed", texts[1])

    def test_old_outbox_messages_are_dropped(self):
        os.makedirs(os.path.join(self.keep, ".outbox"))
        path = os.path.join(self.keep, ".outbox", "1-1.msg")
        with open(path, "w", encoding="utf-8") as f:
            f.write("0\nold")
        os.utime(path, (self.now - 3 * 86400, self.now - 3 * 86400))
        self.keeper.run_once()
        self.assertFalse(os.path.exists(path))
        self.assertEqual(self.tg.messages, [])

    def test_no_telegram_settings(self):
        self.make(TG_BOT_TOKEN="")
        self.unit("lost", "localhost/lost:1")
        self.keeper.run_once()
        self.assertEqual(self.tg.messages, [])
        self.assertEqual(self.notifier.waiting(), 0)

    def test_russian_and_html_escaping(self):
        self.make(UI_LANG="ru", HOST_LABEL="a <b> & c")
        self.unit("lost", "localhost/lost:1")
        self.keeper.run_once()
        text = self.tg.texts()
        self.assertIn("localhost/lost:1 нужен (compose-файл", text)
        self.assertIn("a &lt;b&gt; &amp; c · image-keeper-dockerd", text)


class TestHttp(Base):
    def test_health_and_metrics_endpoints(self):
        self.docker.images = {"localhost/web:1": "w1"}
        self.unit("web", "localhost/web:1")
        server = serve(0, self.keeper, __version__, host="127.0.0.1")
        port = server.server_address[1]
        try:
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=5)
            self.assertEqual(ctx.exception.code, 503)
            ctx.exception.close()
            self.keeper.run_once()
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=5) as resp:
                self.assertEqual(resp.status, 200)
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/metrics", timeout=5) as resp:
                body = resp.read().decode()
            self.assertIn("image_keeper_up 1", body)
            self.assertIn("image_keeper_images 1", body)
            self.assertIn('image_keeper_image_protected{image="localhost/web:1"} 1', body)
            self.assertIn("image_keeper_saves_total 1", body)
            self.assertIn(f'image_keeper_info{{version="{__version__}"}} 1', body)
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
