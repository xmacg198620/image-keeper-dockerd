"""One pass: which images are needed, which copies are old, save the changed ones, tidy up, alert."""

import glob
import logging
import os
import re
import subprocess
import threading
import time

from .docker import ApiError

log = logging.getLogger("image-keeper")

COMPOSE_FILE = re.compile(r"^(docker-)?compose([.-][A-Za-z0-9_.-]+)?\.ya?ml$")
IMAGE_LINE = re.compile(r"""^\s*image\s*:\s*(?:"([^"]*)"|'([^']*)'|([^\s#"']+))""")
COMPOSE_DEPTH = 3          # folders below COMPOSE_DIR that are searched for compose files
SKIP_DIRS = {"node_modules", "vendor", "__pycache__"}


def copy_name(image):
    """localhost/web:1.2 -> localhost_web_1.2 (the same rule as the host script, so both find one file)."""
    return image.replace("/", "_").replace(":", "_")


def lookup_name(image):
    """The tag Docker lists for an image name: no tag means :latest, docker.io/library/ is dropped."""
    if "@" in image:
        return image
    for prefix in ("docker.io/library/", "index.docker.io/library/", "docker.io/", "index.docker.io/"):
        if image.startswith(prefix):
            image = image[len(prefix):]
            break
    last = image.rsplit("/", 1)[-1]
    return image if ":" in last else image + ":latest"


def compose_files(compose_dir, errors=None):
    """compose.yaml, docker-compose.yml, compose.override.yaml and so on, up to COMPOSE_DEPTH folders
    deep. Hidden folders and folders of packages are skipped. Folders that cannot be read are
    collected in errors (when given) instead of being skipped silently."""
    found = []
    base = compose_dir.rstrip(os.sep).count(os.sep)
    for root, dirs, files in os.walk(compose_dir, onerror=errors.append if errors is not None else None,
                                     followlinks=False):
        if root.rstrip(os.sep).count(os.sep) - base >= COMPOSE_DEPTH:
            dirs[:] = []
        else:
            dirs[:] = [d for d in dirs if not d.startswith(".") and d not in SKIP_DIRS]
        found += [os.path.join(root, f) for f in files if COMPOSE_FILE.match(f)]
    return sorted(found)


def images_in(path):
    """Every "image:" value of a compose file. Values with ${variables} are skipped: what they turn
    into is only known to docker compose."""
    images = []
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            m = IMAGE_LINE.match(line)
            if m:
                image = next(g for g in m.groups() if g is not None).strip()
                if image and "$" not in image:
                    images.append(image)
    return images


class Keeper:
    def __init__(self, cfg, api, notifier, clock=time.time):
        self.cfg = cfg
        self.api = api
        self.n = notifier
        self.clock = clock
        self.lock = threading.Lock()
        self.started = clock()
        self.beat = 0.0                 # the loop is alive (also moves during a long save)
        self.api_ok = False             # the last list of images came from the API
        self.api_failing_since = None
        self.compose_ok = False
        self.compose_complete = True    # every compose file could be read on the last pass
        self._told_no_compose = False
        self.last_pass = 0.0
        self.last_duration = 0.0
        self.saves = 0
        self.save_errors = 0
        self.passes = 0
        self.free_bytes = -1
        self.images = {}                # image -> {"present", "copy_bytes", "copy_time", "up_to_date"}

    def touch(self):
        self.beat = self.clock()

    # --- reading ----------------------------------------------------------------------------------
    def wanted(self, container_images):
        """Local images that are needed: named in a compose file, used by a container, or in KEEP_IMAGES."""
        names = []
        self.compose_ok = os.path.isdir(self.cfg.compose_dir)
        self.compose_complete = True
        if self.compose_ok:
            errors = []
            paths = compose_files(self.cfg.compose_dir, errors)
            for exc in errors:
                log.warning("can't read %s: %s", exc.filename or self.cfg.compose_dir, exc)
            self.compose_complete = not errors
            for path in paths:
                try:
                    names += images_in(path)
                except OSError as exc:
                    # the list is incomplete from here on: run_once must not delete copies on it
                    self.compose_complete = False
                    log.warning("can't read %s: %s", path, exc)
        names += list(container_images) + list(self.cfg.keep_images)
        images = set()
        for name in names:
            # not name@sha256:... (an image pinned by digest has no tag to load it back under)
            if name and "@" not in name and self.cfg.keep_regex.search(name):
                images.add(lookup_name(name))
        return sorted(images)

    def base(self, image):
        return os.path.join(self.cfg.keep_dir, copy_name(image))

    @staticmethod
    def read_id(path):
        try:
            with open(path, encoding="utf-8") as f:
                return f.read().strip()
        except OSError:
            return ""

    # --- writing ----------------------------------------------------------------------------------
    def save(self, image, image_id):
        """docker save (through the API) | zstd -> .tmp, then rename; then the .name file, the .id file last."""
        base = self.base(image)
        tmp = base + ".tmp.tar.zst"
        cmd = ["zstd", "-q", "-f", f"-{self.cfg.zstd_level}", "-T2", "-o", tmp]
        started = self.clock()
        try:
            proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        except OSError as exc:
            log.error("can't run zstd: %s", exc)
            return False
        try:
            size = self.api.export(lookup_name(image), proc.stdin, beat=self.touch)
            proc.stdin.close()
            rc = proc.wait(timeout=self.cfg.save_timeout)
            err = proc.stderr.read(300).decode("utf-8", "replace").strip()
        except (ApiError, OSError, subprocess.TimeoutExpired) as exc:
            proc.kill()
            try:
                proc.stdin.close()
            except OSError:
                pass
            proc.wait()
            self._remove(tmp)
            log.error("could not save a copy of %s: %s", image, exc)
            return False
        finally:
            if proc.stderr:
                proc.stderr.close()
        if rc != 0:
            self._remove(tmp)
            log.error("could not save a copy of %s: zstd exit %s %s", image, rc, err)
            return False
        try:
            os.replace(tmp, base + ".tar.zst")
            # the host script reads the name from here: copy_name() can't be turned back into a name
            with open(base + ".name.tmp", "w", encoding="utf-8") as f:
                f.write(lookup_name(image) + "\n")
            os.replace(base + ".name.tmp", base + ".name")
            with open(base + ".id.tmp", "w", encoding="utf-8") as f:
                f.write(image_id + "\n")
            os.replace(base + ".id.tmp", base + ".id")
        except OSError as exc:
            self._remove(tmp)
            log.error("could not save a copy of %s: %s", image, exc)
            return False
        log.info("copy saved: %s (%s, %.1f MB raw, %.1f MB on disk, %.0f s)", image, image_id[:12],
                 size / 1e6, os.path.getsize(base + ".tar.zst") / 1e6, self.clock() - started)
        return True

    @staticmethod
    def _remove(path):
        try:
            os.remove(path)
        except OSError:
            pass

    # --- one pass ---------------------------------------------------------------------------------
    def run_once(self):
        t = self.n.t
        started = self.clock()
        self.touch()
        os.makedirs(self.cfg.keep_dir, mode=0o700, exist_ok=True)
        for pattern in ("*.tmp.tar.zst", "*.id.tmp", "*.name.tmp"):
            for leftover in glob.glob(os.path.join(self.cfg.keep_dir, pattern)):
                self._remove(leftover)        # from a run that was killed
        self.n.flush()

        try:
            tags = self.api.images()
            in_use = self.api.container_images()
        except ApiError as exc:
            self._api_down(str(exc))
            self._finish(started)
            return False
        self._api_up()
        wanted = self.wanted(in_use)
        if not self.compose_ok and not self._told_no_compose:
            log.info("no folder %s: compose files are not read, only containers and KEEP_IMAGES", self.cfg.compose_dir)
        self._told_no_compose = not self.compose_ok

        low = False
        try:
            st = os.statvfs(self.cfg.keep_dir)
            free_mb = st.f_bavail * st.f_frsize // (1024 * 1024)
            self.free_bytes = st.f_bavail * st.f_frsize
        except OSError:
            free_mb = None
        if free_mb is not None:
            if self.cfg.min_free_mb and free_mb < self.cfg.min_free_mb:
                low = True
                log.warning("low disk space: %s MB free, copies are not updated (MIN_FREE_MB=%s)", free_mb, self.cfg.min_free_mb)
                self.n.raise_alert("disk", t(
                    f"⚠️ Low disk space: {free_mb} MB free for the copies. Copies of images are not updated until there is at least {self.cfg.min_free_mb} MB.",
                    f"⚠️ Мало места: под копии свободно {free_mb} МБ. Копии образов не обновляются, пока не будет хотя бы {self.cfg.min_free_mb} МБ."))
            else:
                self.n.resolve("disk", t(
                    f"✅ There is disk space again ({free_mb} MB free), copies of images are updated.",
                    f"✅ Место снова есть (свободно {free_mb} МБ), копии образов обновляются."))

        state = {}
        owners = {}                     # copy name -> the image that has it
        clashed = set()
        for image in wanted:
            self.touch()
            base = self.base(image)
            key = copy_name(image)
            if owners.setdefault(key, image) != image:
                # localhost/a/b:1 and localhost/a_b:1 would write one file: keep only the first one
                log.error("%s and %s would share one copy file (%s): %s is not kept", owners[key], image, key, image)
                clashed.add(key)
                self.n.raise_alert("clash-" + key, t(
                    f"⚠️ {owners[key]} and {image} would share one copy file, so {image} is not kept. Rename one of the images.",
                    f"⚠️ {owners[key]} и {image} попали бы в один файл копии, поэтому {image} не сохраняется. Переименуйте один из образов."))
                state[image] = {"present": bool(tags.get(lookup_name(image))), "copy_bytes": 0, "copy_time": 0.0,
                                "up_to_date": False, "has_copy": False}
                continue
            image_id = tags.get(lookup_name(image), "")
            has_copy = os.path.isfile(base + ".tar.zst")
            up_to_date = has_copy and bool(image_id) and self.read_id(base + ".id") == image_id
            if image_id and not up_to_date and not low:
                if self.save(image, image_id):
                    self.saves += 1
                    has_copy = up_to_date = True
                    self.n.resolve("save-" + key, t(f"✅ The copy of {image} is saved again.",
                                                    f"✅ Копия {image} снова сохранена."))
                else:
                    self.save_errors += 1
                    self.n.raise_alert("save-" + key, t(
                        f"⚠️ Could not save a copy of {image}. If the image is lost now, there is nothing to restore it from. Details: the log of the image-keeper container.",
                        f"⚠️ Не удалось сохранить копию {image}. Если образ сейчас пропадёт, восстановить его будет не из чего. Подробности - в журнале контейнера image-keeper."))
            if image_id and up_to_date:
                self.n.resolve("lost-" + key, t(f"✅ {image} is back, its copy is saved.",
                                                f"✅ {image} снова есть, копия сохранена."))
            if not image_id and not has_copy:
                log.warning("no image %s and no copy of it", image)
                self.n.raise_alert("lost-" + key, t(
                    f"⚠️ {image} is needed (a compose file, a container or KEEP_IMAGES), but there is no such image and no copy. docker compose up will fail for it: rebuild the image.",
                    f"⚠️ {image} нужен (compose-файл, контейнер или KEEP_IMAGES), но такого образа нет, и копии нет. docker compose up с ним не пройдёт: пересоберите образ."))
            copy_bytes, copy_time = 0, 0.0
            if has_copy:
                try:
                    copy_bytes = os.path.getsize(base + ".tar.zst")
                    copy_time = os.path.getmtime(base + ".tar.zst")
                except OSError:
                    pass
            state[image] = {"present": bool(image_id), "copy_bytes": copy_bytes, "copy_time": copy_time,
                            "up_to_date": up_to_date, "has_copy": has_copy}

        for key, image in owners.items():
            if key not in clashed:
                self.n.resolve("clash-" + key, t(f"✅ The copy file of {image} belongs to one image again.",
                                                 f"✅ Файл копии {image} снова принадлежит одному образу."))

        # An empty list more likely means the compose files are being rewritten or the folder is not
        # mounted right now than that no image is needed any more, so then nothing is deleted. The
        # same holds when a compose file or folder could not be read: the list is incomplete, and
        # an image missing from it may only be missing because its file was unreadable.
        if wanted and self.compose_complete:
            keep = {copy_name(i) for i in wanted}
            for path in glob.glob(os.path.join(self.cfg.keep_dir, "*.tar.zst")):
                name = os.path.basename(path)[: -len(".tar.zst")]
                if name not in keep:
                    self._remove(path)
                    self._remove(path[: -len(".tar.zst")] + ".id")
                    self._remove(path[: -len(".tar.zst")] + ".name")
                    log.info("copy removed, this image is not needed any more: %s", name)
            self.n.forget(keep)
        elif wanted:
            log.info("some compose files could not be read: old copies are left as they are")
        else:
            log.info("no needed images match KEEP_REGEX: old copies are left as they are")

        with self.lock:
            self.images = state
        self._finish(started)
        return True

    def _finish(self, started):
        self.passes += 1
        self.last_pass = self.clock()
        self.last_duration = self.last_pass - started
        self.touch()

    def _api_down(self, error):
        t = self.n.t
        now = self.clock()
        if self.api_ok or self.api_failing_since is None:
            log.error("%s", error)
            self.api_failing_since = self.api_failing_since or now
        self.api_ok = False
        if now - self.api_failing_since >= self.cfg.api_alert_minutes * 60:
            self.n.raise_alert("api", t(
                f"⚠️ image-keeper can't read the list of images ({error}). Copies are not updated.",
                f"⚠️ image-keeper не может прочитать список образов ({error}). Копии не обновляются."))

    def _api_up(self):
        if not self.api_ok and self.api_failing_since is not None:
            log.info("Docker API is back")
        self.api_ok = True
        self.api_failing_since = None
        self.n.resolve("api", self.n.t("✅ image-keeper reads the list of images again.",
                                       "✅ image-keeper снова читает список образов."))

    # --- health and metrics -----------------------------------------------------------------------
    def healthy(self):
        """Alive and the API answered on the last try. It turns healthy as soon as the first list of
        images is read, before the first copies are saved: those may take minutes on a new host."""
        fresh = self.clock() - self.beat < self.cfg.poll_seconds * 3 + 60
        return self.api_ok and fresh

    def metrics(self, version):
        def esc(value):
            return str(value).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")

        with self.lock:
            images = dict(self.images)
        lines = [
            "# HELP image_keeper_info Version of image-keeper-dockerd.",
            "# TYPE image_keeper_info gauge",
            f'image_keeper_info{{version="{esc(version)}"}} 1',
            "# HELP image_keeper_up 1 if the last pass could read the Docker API.",
            "# TYPE image_keeper_up gauge",
            f"image_keeper_up {1 if self.api_ok else 0}",
            "# HELP image_keeper_images Local images that are needed.",
            "# TYPE image_keeper_images gauge",
            f"image_keeper_images {len(images)}",
            "# HELP image_keeper_image_protected 1 if the image is safe: an up-to-date copy, or no image but a copy.",
            "# TYPE image_keeper_image_protected gauge",
        ]
        for image, s in sorted(images.items()):
            ok = s["up_to_date"] or (not s["present"] and s["has_copy"])
            lines.append(f'image_keeper_image_protected{{image="{esc(image)}"}} {1 if ok else 0}')
        lines += ["# HELP image_keeper_image_present 1 if the image is in the Docker storage.",
                  "# TYPE image_keeper_image_present gauge"]
        for image, s in sorted(images.items()):
            lines.append(f'image_keeper_image_present{{image="{esc(image)}"}} {1 if s["present"] else 0}')
        lines += ["# HELP image_keeper_copy_bytes Size of the copy on disk.",
                  "# TYPE image_keeper_copy_bytes gauge"]
        for image, s in sorted(images.items()):
            lines.append(f'image_keeper_copy_bytes{{image="{esc(image)}"}} {s["copy_bytes"]}')
        lines += ["# HELP image_keeper_copy_timestamp_seconds When the copy was written.",
                  "# TYPE image_keeper_copy_timestamp_seconds gauge"]
        for image, s in sorted(images.items()):
            lines.append(f'image_keeper_copy_timestamp_seconds{{image="{esc(image)}"}} {s["copy_time"]:.0f}')
        lines += [
            "# HELP image_keeper_saves_total Copies saved since the start.",
            "# TYPE image_keeper_saves_total counter",
            f"image_keeper_saves_total {self.saves}",
            "# HELP image_keeper_save_errors_total Copies that could not be saved since the start.",
            "# TYPE image_keeper_save_errors_total counter",
            f"image_keeper_save_errors_total {self.save_errors}",
            "# HELP image_keeper_last_pass_timestamp_seconds End of the last pass.",
            "# TYPE image_keeper_last_pass_timestamp_seconds gauge",
            f"image_keeper_last_pass_timestamp_seconds {self.last_pass:.0f}",
            "# HELP image_keeper_last_pass_duration_seconds How long the last pass took.",
            "# TYPE image_keeper_last_pass_duration_seconds gauge",
            f"image_keeper_last_pass_duration_seconds {self.last_duration:.3f}",
            "# HELP image_keeper_disk_free_bytes Free space where the copies are.",
            "# TYPE image_keeper_disk_free_bytes gauge",
            f"image_keeper_disk_free_bytes {self.free_bytes}",
            "# HELP image_keeper_alerts_active Problems that were reported and are not over.",
            "# TYPE image_keeper_alerts_active gauge",
            f"image_keeper_alerts_active {self.n.active()}",
            "# HELP image_keeper_outbox_messages Telegram messages that wait for the network.",
            "# TYPE image_keeper_outbox_messages gauge",
            f"image_keeper_outbox_messages {self.n.waiting()}",
            "# HELP image_keeper_telegram_sent_total Telegram messages sent since the start.",
            "# TYPE image_keeper_telegram_sent_total counter",
            f"image_keeper_telegram_sent_total {self.n.sent}",
            "# HELP image_keeper_telegram_failed_total Telegram messages that failed since the start.",
            "# TYPE image_keeper_telegram_failed_total counter",
            f"image_keeper_telegram_failed_total {self.n.failed}",
        ]
        return "\n".join(lines) + "\n"
