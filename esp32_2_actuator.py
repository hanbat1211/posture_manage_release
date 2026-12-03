# ESP32 #2 - 액추에이터·상태 판단 파트 (MicroPython / Thonny)
# 역할: ESP32 #1에 BLE로 연결해 조도·온도·IR·상태·오늘 공부 시간을 받고,
#       Firebase에서 자세 결과를 읽어서
#       조도 -> 네오픽셀 전등, 온도·공부 시간 -> OLED, 자세 -> OLED 알림 + 버저 멜로디
#
# 상태(ESP32 #1이 정해서 보내줘요)
#   OFF   : 버튼으로 끈 상태 -> 전등 끔, 자세 알림 없음
#   READY : 자리에 사람이 없음 -> 전등 끔, 자세 알림 없음
#   ON    : 앉아 있음 -> 조도에 따라 전등, 잘못된 자세가 이어지면 알림
#
# WiFi가 없어도 BLE로 받는 기능(전등, 온도·공부 시간·상태 표시)은 계속 동작해요.
#   (자세 결과는 Firebase에서 읽기 때문에 자세 알림만 WiFi가 필요해요)
# BLE가 끊겨도 자세는 WiFi로 계속 읽어서 OLED에 보여줘요.
#   (OFF/자리 비움인지 알 수 없어서 전등·자세 알림은 BLE가 다시 연결될 때까지 쉬어요)
# 준비물: Thonny > 도구 > 패키지 관리 에서 "micropython-ssd1306" 설치 (ssd1306.py)
# 참고: 기본 OLED 글꼴은 영문/숫자만 표시돼서 화면 문구는 영어로 썼어요.

import time, json, struct, gc
import network, bluetooth
from machine import Pin, I2C, PWM
from micropython import const
import neopixel
import ssd1306
try:
    import urequests as requests
except ImportError:
    import requests

# ===== 설정 (본인 환경에 맞게 수정) =====
WIFI_SSID = "와이파이이름"
WIFI_PASS = "와이파이비밀번호"
DB_URL = "https://posturemanage-default-rtdb.firebaseio.com"  # 끝에 / 없이

# Firebase 로그인 (Authentication > 이메일/비밀번호)
API_KEY = "AIzaSyBKVTyS6sXuoib_CTjkBjpqEvm2HQ1PWg8"   # 콘솔 > 프로젝트 설정(톱니바퀴) > 일반 > "웹 API 키"
AUTH_EMAIL = "esp32_2_test@gmail.com"
AUTH_PASS = "esp32_2_test@gmail.com"

OLED_SCL, OLED_SDA = 22, 21
NP_PIN, NP_COUNT = 5, 12
LED_COLOR = (255, 190, 110)     # 전등 색 (따뜻한 흰색)

BUZZER_PIN = 2
BUZZER_TYPE = "passive"         # "passive"(수동 부저: 음 높낮이로 멜로디) / "active"(능동 부저: 삐 소리 리듬만)
BUZZER_ACTIVE_LOW = False       # LOW에서 소리 나는 모듈(저전위 트리거)이면 True. 켜자마자 계속 울리면 바꿔 보세요
BUZZER_DUTY = 32768             # 소리 크기 (0~65535). 줄이면 작아져요 (독서실이면 4000~10000 정도)
MELODY = [(1047, 110), (1319, 110), (1568, 110), (0, 60), (2093, 240)]   # (주파수 Hz, 길이 ms), 0 = 쉼표

DEVICE_NAME = b"SEAT1"          # ESP32 #1 파일의 DEVICE_NAME 과 같아야 해요
# BLE 서비스/특성 주소(UUID) - ESP32 #1 파일과 같아야 해요
SVC_UUID = bluetooth.UUID("6f1c0001-2b7d-4e8a-9c3f-5a4b3c2d1e0f")
CHR_UUID = bluetooth.UUID("6f1c0002-2b7d-4e8a-9c3f-5a4b3c2d1e0f")

LIGHT_ON_BELOW = 1200           # 밝기 값이 이 값보다 작으면 전등 켬
LIGHT_OFF_ABOVE = 1600          # 이 값보다 크면 전등 끔 (두 값을 다르게 두면 깜빡임 방지)
                                # 조도 센서 회로가 반대(밝을수록 값이 작음)라면 부등호를 반대로 바꾸세요
TEMP_MIN, TEMP_MAX = 20.0, 26.0 # 적정 온도 범위(℃) - 직접 정하세요
BAD_SECONDS = 5                 # 바르지 않은 자세가 이 시간 이상 이어지면 알림 (멜로디는 한 번만)
ALERT_POSTURES = ("turtle", "bad")   # 알림 대상: 거북목, 잘못된 자세 (잘못된 자세만 원하면 ("bad",))
LINK_TIMEOUT_MS = 15000         # BLE 값이 이 시간 동안 안 오면 센서 끊김으로 처리
CAM_TIMEOUT_MS = 15000          # 자세 데이터가 이 시간 동안 갱신 안 되면 카메라 꺼짐으로 처리
POSTURE_PERIOD_MS = 2000
WIFI_RETRY_MS = 20000           # WiFi가 안 되면 이 간격으로 다시 연결 시도
HTTP_TIMEOUT = 5                # Firebase 요청 제한 시간(초)

OFF, READY, ON = 0, 1, 2
STATE_TXT = ("OFF", "READY", "ON")
POSE_TXT = {"good": "GOOD", "turtle": "TURTLE NECK", "bad": "BAD"}
ALERT_TXT = {"turtle": "FIX YOUR NECK!", "bad": "SIT UP STRAIGHT!"}

# ===== 하드웨어 =====
BUZ_ON = 0 if BUZZER_ACTIVE_LOW else 1
buz = Pin(BUZZER_PIN, Pin.OUT, value=1 - BUZ_ON)   # 켜자마자 조용한 상태로
i2c = I2C(0, scl=Pin(OLED_SCL), sda=Pin(OLED_SDA), freq=400000)
oled = ssd1306.SSD1306_I2C(128, 64, i2c)
np = neopixel.NeoPixel(Pin(NP_PIN), NP_COUNT)


def set_lamp(on):
    color = LED_COLOR if on else (0, 0, 0)
    for i in range(NP_COUNT):
        np[i] = color
    np.write()


_shown = None


def show(lines):
    global _shown
    if lines == _shown:        # 내용이 같으면 다시 그리지 않아요 (깜빡임 방지)
        return
    _shown = lines
    oled.fill(0)
    for i, text in enumerate(lines):
        oled.text(text[:16], 0, i * 11)
    oled.show()


def _duty(pwm, v16):
    try:
        pwm.duty_u16(v16)
    except AttributeError:      # 오래된 펌웨어: 0~1023
        pwm.duty(v16 >> 6)


def play_melody():
    # 짧은 멜로디를 한 번 울려요 (약 0.6초)
    if BUZZER_TYPE == "passive":
        on = 65535 - BUZZER_DUTY if BUZZER_ACTIVE_LOW else BUZZER_DUTY
        quiet = 65535 if BUZZER_ACTIVE_LOW else 0
        try:
            pwm = PWM(Pin(BUZZER_PIN), freq=1000, duty_u16=quiet)
        except (TypeError, ValueError):
            pwm = PWM(Pin(BUZZER_PIN), freq=1000, duty=quiet >> 6)
        try:
            for freq, ms in MELODY:
                if freq:
                    pwm.freq(freq)
                    _duty(pwm, on)
                else:
                    _duty(pwm, quiet)
                time.sleep_ms(ms)
                _duty(pwm, quiet)
                time.sleep_ms(20)
        finally:
            pwm.deinit()
            Pin(BUZZER_PIN, Pin.OUT, value=1 - BUZ_ON)
    else:
        for freq, ms in MELODY:
            buz.value(BUZ_ON if freq else 1 - BUZ_ON)
            time.sleep_ms(ms)
            buz.value(1 - BUZ_ON)
            time.sleep_ms(20)


def hms(sec):
    return "%02d:%02d:%02d" % (sec // 3600, sec % 3600 // 60, sec % 60)


def temp_status(t):
    if t is None:
        return "--"
    if t > TEMP_MAX:
        return "HOT"
    if t < TEMP_MIN:
        return "COLD"
    return "OK"


# ===== BLE: ESP32 #1을 찾아 연결하고 값을 받아요 (이 보드는 "중앙기기" 역할) =====
_IRQ_SCAN_RESULT = const(5)
_IRQ_SCAN_DONE = const(6)
_IRQ_PERIPHERAL_CONNECT = const(7)
_IRQ_PERIPHERAL_DISCONNECT = const(8)
_IRQ_GATTC_SERVICE_RESULT = const(9)
_IRQ_GATTC_SERVICE_DONE = const(10)
_IRQ_GATTC_CHARACTERISTIC_RESULT = const(11)
_IRQ_GATTC_CHARACTERISTIC_DONE = const(12)
_IRQ_GATTC_READ_RESULT = const(15)
_IRQ_GATTC_NOTIFY = const(18)


class Link:
    # 단계: idle(쉬는 중) -> scan(찾는 중) -> connect(연결 중) -> discover(정보 확인) -> ready(값 받는 중)
    def __init__(self):
        self.ble = bluetooth.BLE()
        self.ble.active(True)
        self.ble.irq(self._irq)
        self.data = None
        self.rx_ms = None
        self.fails = 0
        self.last_read = 0
        self.missed = False
        self._reset("idle")

    def _reset(self, st):
        self.st = st
        self.t = time.ticks_ms()
        self.addr = None
        self.conn = None
        self.rng = None
        self.vh = None

    def _irq(self, event, data):
        if event == _IRQ_SCAN_RESULT:
            addr_type, addr, adv_type, rssi, adv = data
            if self.st == "scan" and self.addr is None and adv_type in (0, 1) and DEVICE_NAME in bytes(adv):
                self.addr = (addr_type, bytes(addr))
                self.ble.gap_scan(None)                 # 찾았으면 검색 중지 -> SCAN_DONE
        elif event == _IRQ_SCAN_DONE:
            if self.st == "scan":
                if self.addr:
                    self.st = "connect"
                    self.t = time.ticks_ms()
                    try:
                        self.ble.gap_connect(self.addr[0], self.addr[1])
                    except OSError as e:
                        print("BLE 연결 요청 실패:", e)
                        self.drop()
                else:
                    if not self.missed:
                        print("BLE: ESP32 #1(%s)을 못 찾음 -> 계속 찾는 중" % DEVICE_NAME.decode())
                        self.missed = True
                    self._reset("idle")
        elif event == _IRQ_PERIPHERAL_CONNECT:
            conn, _, _ = data
            if self.st == "connect":
                self.conn = conn
                self.st = "discover"
                self.t = time.ticks_ms()
                self.ble.gattc_discover_services(conn)
        elif event == _IRQ_PERIPHERAL_DISCONNECT:
            conn, _, _ = data
            if (self.conn is not None and conn == self.conn) or (self.conn is None and self.st == "connect"):
                print("BLE: 연결 끊김" if self.st == "ready" else "BLE: 연결 실패")
                self._reset("idle")
                self.fails += 1
        elif event == _IRQ_GATTC_SERVICE_RESULT:
            conn, start, end, uuid = data
            if conn == self.conn and uuid == SVC_UUID:
                self.rng = (start, end)
        elif event == _IRQ_GATTC_SERVICE_DONE:
            if self.st == "discover":
                if self.rng:
                    self.ble.gattc_discover_characteristics(self.conn, self.rng[0], self.rng[1])
                else:
                    print("BLE: 센서 서비스가 없어요 (UUID 확인)")
                    self.drop()
        elif event == _IRQ_GATTC_CHARACTERISTIC_RESULT:
            conn, _, value_handle, _, uuid = data
            if conn == self.conn and uuid == CHR_UUID:
                self.vh = value_handle
        elif event == _IRQ_GATTC_CHARACTERISTIC_DONE:
            if self.st == "discover":
                if self.vh:
                    self.st = "ready"
                    self.t = time.ticks_ms()
                    self.fails = 0
                    self.missed = False
                    print("BLE: ESP32 #1 연결 완료")
                    self.read()
                else:
                    print("BLE: 센서 특성이 없어요 (UUID 확인)")
                    self.drop()
        elif event == _IRQ_GATTC_NOTIFY or event == _IRQ_GATTC_READ_RESULT:
            conn, value_handle, payload = data
            if conn == self.conn and value_handle == self.vh:
                self.data = bytes(payload)
                self.rx_ms = time.ticks_ms()

    def read(self):
        # 알림(notify)이 안 올 때를 대비해 직접 읽기
        if self.conn is not None and self.vh:
            try:
                self.ble.gattc_read(self.conn, self.vh)
            except OSError:
                pass

    def drop(self):
        c = self.conn
        self._reset("idle")
        self.fails += 1
        try:
            if c is not None:
                self.ble.gap_disconnect(c)
            else:
                self.ble.gap_connect(None)     # 진행 중인 연결 요청 취소 (지원하는 펌웨어만)
        except Exception:
            pass

    def service(self, now):
        # 메인 루프에서 계속 불러요: 끊기면 다시 찾고, 멈춘 단계는 시간 초과로 정리해요
        age = time.ticks_diff(now, self.t)
        if self.st == "idle":
            if age < 1000:
                return
            if self.fails >= 3:                # 여러 번 실패하면 BLE를 껐다 켜요
                print("BLE: 다시 시작")
                self.fails = 0
                try:
                    self.ble.active(False)
                    self.ble.active(True)
                    self.ble.irq(self._irq)
                except Exception as e:
                    print("BLE 재시작 실패:", e)
            self._reset("scan")
            try:
                self.ble.gap_scan(8000, 100000, 50000)   # 8초 동안 찾기 (WiFi와 같이 쓰려고 절반만 듣기)
            except OSError as e:
                print("BLE 검색 시작 실패:", e)
                self._reset("idle")
        elif self.st == "scan" and age > 10000:
            self._reset("idle")
        elif self.st in ("connect", "discover") and age > 8000:
            print("BLE: 연결 시간 초과")
            self.drop()
        elif self.st == "ready":
            rx_age = age if self.rx_ms is None else time.ticks_diff(now, self.rx_ms)
            if rx_age > 2500 and time.ticks_diff(now, self.last_read) > 2000:
                self.last_read = now
                self.read()
            if rx_age > 30000:
                print("BLE: 값이 안 와서 다시 연결")
                self.drop()


def decode(b):
    # ESP32 #1이 보낸 11바이트 -> (조도, 온도, IR, 상태, 오늘 공부 초)
    if b is None or len(b) < 11:
        return None
    light, t10, ir, st, study, _ = struct.unpack("<HhBBIB", b[:11])
    return light, (None if t10 == -999 else t10 / 10), ir, st, study


# ===== WiFi (기다리지 않는 방식: 연결이 안 돼도 다른 기능은 계속 돌아가요) =====
wlan = network.WLAN(network.STA_IF)
wlan.active(True)
_wifi_try = None


def wifi_service():
    global _wifi_try
    if wlan.isconnected():
        return True
    now = time.ticks_ms()
    if _wifi_try is None or time.ticks_diff(now, _wifi_try) >= WIFI_RETRY_MS:
        _wifi_try = now
        try:
            wlan.disconnect()
        except Exception:
            pass
        try:
            wlan.connect(WIFI_SSID, WIFI_PASS)
            print("WiFi 연결 시도:", WIFI_SSID)
        except Exception as e:
            print("WiFi 연결 시도 실패:", e)
    return False


# ===== Firebase: 자세 결과 읽기 =====
_timeout_ok = True


def http(method, url, body=None):
    # (HTTP 코드, 응답 글자)를 돌려줘요
    global _timeout_ok
    gc.collect()
    kw = {}
    if body is not None:
        kw["data"] = body
        kw["headers"] = {"Content-Type": "application/json"}
    if _timeout_ok:
        try:
            r = requests.request(method, url, timeout=HTTP_TIMEOUT, **kw)
        except TypeError:          # 오래된 urequests는 timeout을 몰라요
            _timeout_ok = False
            r = requests.request(method, url, **kw)
    else:
        r = requests.request(method, url, **kw)
    try:
        return r.status_code, r.text
    finally:
        r.close()


# ----- Firebase 로그인: 이메일/비밀번호로 토큰(idToken)을 받아 요청마다 ?auth= 로 붙여요 -----
id_token = None
token_expire_ms = 0
next_login_ms = None


def sign_in():
    global id_token, token_expire_ms, next_login_ms
    next_login_ms = time.ticks_add(time.ticks_ms(), 30000)   # 실패하면 30초 뒤에 다시 시도
    url = "https://identitytoolkit.googleapis.com/v1/accounts:signInWithPassword?key=" + API_KEY
    body = json.dumps({"email": AUTH_EMAIL, "password": AUTH_PASS, "returnSecureToken": True})
    try:
        code, text = http("POST", url, body)
        d = json.loads(text)
    except Exception as e:
        print("로그인 요청 실패:", e)
        return False
    if "idToken" in d:
        id_token = d["idToken"]
        # 토큰은 보통 1시간 유효해요. 만료 5분 전에 다시 로그인해요.
        token_expire_ms = time.ticks_add(time.ticks_ms(), (int(d.get("expiresIn", "3600")) - 300) * 1000)
        print("Firebase 로그인 OK")
        return True
    print("Firebase 로그인 실패:", d.get("error", {}).get("message", "HTTP %d" % code))
    id_token = None
    return False


def ensure_token():
    now = time.ticks_ms()
    if id_token is not None and time.ticks_diff(now, token_expire_ms) < 0:
        return True
    if next_login_ms is not None and time.ticks_diff(now, next_login_ms) < 0:
        return False
    return sign_in()


posture = "good"        # "good"(좋은 자세) / "turtle"(거북목) / "bad"(잘못된 자세)
last_beat = None
beat_seen = False
last_beat_ms = None


def poll_posture():
    global posture, last_beat, beat_seen, last_beat_ms, id_token
    if not ensure_token():
        return
    try:
        code, text = http("GET", DB_URL + "/seat/posture.json?auth=" + id_token)
    except Exception as e:
        print("자세 읽기 실패:", e)
        return
    if code in (401, 403):
        print("DB 거부 HTTP", code, "-> 보안 규칙/로그인 확인")
        id_token = None             # 다음 주기에 다시 로그인
        return
    if code != 200:
        print("자세 읽기 실패 HTTP", code)
        return
    try:
        d = json.loads(text)
    except ValueError:
        return
    if not isinstance(d, dict):
        return
    posture = d.get("state", "good")
    beat = d.get("beat")
    if beat_seen and beat != last_beat:     # beat 값이 바뀌면 카메라 화면이 살아 있는 거예요
        last_beat_ms = time.ticks_ms()
    last_beat = beat
    beat_seen = True


# ===== 화면 =====
def pose_line(wifi, cam_ok):
    # 자세는 Firebase(WiFi)에서 읽어요. BLE 연결과는 관계없어요
    if not wifi:
        return "Pose NO WIFI"
    if not cam_ok:
        return "Pose NO CAM"
    return "Pose " + POSE_TXT.get(posture, str(posture).upper())


def screen(link, link_ok, wifi, light, lamp_on, temp, ir, st, study, cam_ok, alert):
    name = STATE_TXT[st] if link_ok and st in (OFF, READY, ON) else "----"
    top = "%-5s IR:%s %s %s" % (name, ir if link_ok and ir is not None else "-",
                               "B" if link_ok else "-", "W" if wifi else "-")      # B=BLE, W=WiFi
    if not link_ok:
        # BLE가 끊겨도 자세는 계속 보여줘요 (알림·멜로디는 ESP32 #1에서 ON 상태를 받아야 울려요)
        return [top, "Sensor LOST", "BLE: " + link.st, "", pose_line(wifi, cam_ok), ""]
    tline = "Temp %sC %s" % (("%.1f" % temp) if temp is not None else "--", temp_status(temp))
    lline = "Light %s %s" % (light if light is not None else "--", "ON" if lamp_on else "OFF")
    sline = "Study " + (hms(study) if study is not None else "--:--:--")
    if st == ON:
        return [top, tline, lline, sline, pose_line(wifi, cam_ok), ALERT_TXT.get(posture, "") if alert else ""]
    if st == READY:
        return [top, tline, lline, sline, "", "Please sit down"]
    return [top, tline, lline, sline, "", "Press button"]


# ===== 메인 =====
def main():
    show(["SEAT MONITOR", "Starting...", "", "", "", ""])
    set_lamp(False)
    link = Link()
    light = temp = ir = study = None
    st = OFF
    seen = None
    lamp_on = False
    bad_since = None
    alerted = False
    last_poll = time.ticks_add(time.ticks_ms(), -POSTURE_PERIOD_MS)
    wifi_was = False

    while True:
        now = time.ticks_ms()
        wifi = wifi_service()
        if wifi != wifi_was:
            wifi_was = wifi
            print("WiFi 연결됨: " + wlan.ifconfig()[0] if wifi else "WiFi 끊김 (BLE 기능은 계속 동작)")
        link.service(now)

        # 1) 센서 값 갱신 (BLE)
        if link.data is not None and link.data is not seen:
            seen = link.data
            v = decode(seen)
            if v:
                light, temp, ir, st, study = v
        link_ok = (link.st == "ready" and link.rx_ms is not None
                   and time.ticks_diff(now, link.rx_ms) < LINK_TIMEOUT_MS)

        # 2) 자세 값 갱신 (Firebase, WiFi 있을 때만)
        if wifi and time.ticks_diff(now, last_poll) >= POSTURE_PERIOD_MS:
            last_poll = now
            poll_posture()
            now = time.ticks_ms()
        cam_ok = wifi and last_beat_ms is not None and time.ticks_diff(now, last_beat_ms) < CAM_TIMEOUT_MS

        # 3) 작동 여부: ESP32 #1과 연결돼 있고 상태가 ON일 때만 작동
        active = link_ok and st == ON

        # 4) 조도 -> 전등 (히스테리시스)
        if active and light is not None:
            if not lamp_on and light < LIGHT_ON_BELOW:
                lamp_on = True
                set_lamp(True)
            elif lamp_on and light > LIGHT_OFF_ABOVE:
                lamp_on = False
                set_lamp(False)
        elif lamp_on:
            lamp_on = False
            set_lamp(False)

        # 5) 자세: 거북목/잘못된 자세가 BAD_SECONDS 이상 이어지면 알림 (멜로디는 한 번만)
        wrong = active and cam_ok and posture in ALERT_POSTURES
        if wrong:
            if bad_since is None:
                bad_since = now
        else:
            bad_since = None
            alerted = False          # 자세가 좋아지면 다음 알림을 준비
        alert = wrong and time.ticks_diff(now, bad_since) >= BAD_SECONDS * 1000

        # 6) OLED
        show(screen(link, link_ok, wifi, light, lamp_on, temp, ir, st, study, cam_ok, alert))

        # 7) 버저: 알림이 시작될 때 멜로디 1회
        if alert and not alerted:
            alerted = True
            print("자세 알림:", posture)
            play_melody()

        time.sleep_ms(100)


main()
