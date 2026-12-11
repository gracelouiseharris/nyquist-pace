/*
  imu_stream_node.ino  —  XIAO nRF52840 Sense running-IMU node, v2 (streaming)

  What it does
  - Samples gyro + accel at 104 Hz through the LSM6DS3TR-C's own FIFO (about 3 s of
    buffer inside the IMU), so flash erases and BLE never cause missed samples.
  - Writes every sample to a ring buffer in the 2 MB QSPI flash (about 26 minutes deep).
  - Streams the ring to the phone over BLE. The phone ACKs what it has saved; anything
    not ACKed (for example while the phone was out of range) is resent on reconnect.
  - Stores its location tag ("L-thigh", "R-ankle", ...) in flash, so left/right is
    never ambiguous again. Set it from the app or over USB serial.

  Board package: Seeed nRF52 Boards (non-mbed) -> "Seeed XIAO nRF52840 Sense"
  Libraries:     Seeed Arduino LSM6DS3, Adafruit SPIFlash (same as the logger)

  USB serial commands (115200, newline):
    i          info
    d          dump everything in flash as CSV (stops logging, reboots after)
    E          erase all logged data (keeps the location tag), reboots
    L<name>    set location, e.g. "LL-thigh" sets "L-thigh"

  Data record (128 bytes, identical in flash and over BLE, little-endian):
    u32 firstSample   sample index (since power-on) of s[0]
    u16 session       increments every power-on
    u8  flags         bit0 = IMU FIFO overflowed before this record, bit1 = first record of session
    u8  batt          (battery mV - 2000) / 10
    i16 s[10][6]      gx gy gz (0.070 dps/LSB)  ax ay az (0.000488 g/LSB)
*/

#include <bluefruit.h>
#include <LSM6DS3.h>
#include <Wire.h>
#include <Adafruit_SPIFlash.h>

#define FW_VERSION 2
#define DEBUG_HEARTBEAT 1     // prints a status line every 2 s on USB serial (Serial Monitor, 115200)
#define DBG(...) do { if (DEBUG_HEARTBEAT) { Serial.printf(__VA_ARGS__); } } while (0)

// ---------------------------------------------------------------- BLE UUIDs
// Service a3c80100-5b6e-4f6a-9d2e-0c1f2e3d4c5b, chars ...0101 data, ...0102 ctrl,
// ...0103 status, ...0104 location. Arrays are LSB first as Bluefruit expects.
static const uint8_t UUID_SVC[16]  = {0x5B,0x4C,0x3D,0x2E,0x1F,0x0C,0x2E,0x9D,0x6A,0x4F,0x6E,0x5B,0x00,0x01,0xC8,0xA3};
static const uint8_t UUID_DATA[16] = {0x5B,0x4C,0x3D,0x2E,0x1F,0x0C,0x2E,0x9D,0x6A,0x4F,0x6E,0x5B,0x01,0x01,0xC8,0xA3};
static const uint8_t UUID_CTRL[16] = {0x5B,0x4C,0x3D,0x2E,0x1F,0x0C,0x2E,0x9D,0x6A,0x4F,0x6E,0x5B,0x02,0x01,0xC8,0xA3};
static const uint8_t UUID_STAT[16] = {0x5B,0x4C,0x3D,0x2E,0x1F,0x0C,0x2E,0x9D,0x6A,0x4F,0x6E,0x5B,0x03,0x01,0xC8,0xA3};
static const uint8_t UUID_LOC[16]  = {0x5B,0x4C,0x3D,0x2E,0x1F,0x0C,0x2E,0x9D,0x6A,0x4F,0x6E,0x5B,0x04,0x01,0xC8,0xA3};

BLEService        svc(UUID_SVC);
BLECharacteristic dataChar(UUID_DATA);
BLECharacteristic ctrlChar(UUID_CTRL);
BLECharacteristic statChar(UUID_STAT);
BLECharacteristic locChar(UUID_LOC);

// ---------------------------------------------------------------- record + flash layout
const int SAMPLES_PER_REC = 10;
struct __attribute__((packed)) Record {
  uint32_t firstSample;
  uint16_t session;
  uint8_t  flags;
  uint8_t  batt;
  int16_t  s[SAMPLES_PER_REC][6];
};
static_assert(sizeof(Record) == 128, "Record must be 128 bytes");

const uint32_t REC_BYTES       = 128;
const uint32_t SECTOR_BYTES    = 4096;
const uint32_t RECS_PER_SECTOR = SECTOR_BYTES / REC_BYTES;          // 32
const uint32_t RING_SECTORS    = 511;                               // last sector = config
const uint32_t RING_RECS       = RING_SECTORS * RECS_PER_SECTOR;    // 16352 records = 163520 samples
const uint32_t CONFIG_ADDR     = RING_SECTORS * SECTOR_BYTES;
const uint32_t CONFIG_MAGIC    = 0x52554E32;                        // "RUN2"

struct __attribute__((packed)) Config {
  uint32_t magic;
  char     location[16];
};

// ---------------------------------------------------------------- hardware
Adafruit_FlashTransport_QSPI flashTransport;
Adafruit_SPIFlash flash(&flashTransport);
SPIFlash_Device_t p25q16h;
LSM6DS3 imu(I2C_MODE, 0x6A);

bool startFlash() {                      // same explicit P25Q16H setup that fixed the logger
  memset(&p25q16h, 0, sizeof(p25q16h));
  p25q16h.total_size = 1UL << 21;
  p25q16h.start_up_time_us = 5000;
  p25q16h.manufacturer_id = 0x85;
  p25q16h.memory_type = 0x60;
  p25q16h.capacity = 0x15;
  p25q16h.max_clock_speed_mhz = 55;
  p25q16h.quad_enable_bit_mask = 0x02;
  p25q16h.has_sector_protection = false;
  p25q16h.supports_fast_read = true;
  p25q16h.supports_qspi = true;
  p25q16h.supports_qspi_writes = true;
  p25q16h.write_status_register_split = false;
  p25q16h.single_status_byte = false;
  p25q16h.is_fram = false;
  flashTransport.begin();
  flashTransport.runCommand(0xAB);       // release from deep power-down
  delay(1);
  return flash.begin(&p25q16h, 1);
}

// ---------------------------------------------------------------- state
Config   cfg;
uint16_t session = 1;
uint32_t sessStart = 0;          // ring index of this session's record 0
uint32_t sampleCount = 0;        // samples taken this session
uint32_t recCount = 0;           // records written this session (k = 0..recCount-1)
uint32_t ackK = 0;               // phone has saved all records < ackK
uint32_t sendK = 0;              // next record to notify
uint16_t overruns = 0;
bool     overrunFlag = false;
uint16_t battMv = 0;
bool     okFlash = false, okImu = false;
uint16_t lastFifoWords = 0;
uint32_t lastFifoStatusErr = 0;

Record   cur;
int      curN = 0;

// written from the BLE task, applied in loop()
volatile bool     pendAck = false, pendRewind = false, pendLoc = false;
volatile uint16_t pendAckSession = 0;
volatile uint32_t pendAckSample = 0;
char              pendLocBuf[16];

uint32_t ringIndex(uint32_t k) { return (sessStart + k) % RING_RECS; }

// ---------------------------------------------------------------- LEDs (active low)
void led(bool r, bool g, bool b) {
  digitalWrite(LED_RED, !r); digitalWrite(LED_GREEN, !g); digitalWrite(LED_BLUE, !b);
}

// ---------------------------------------------------------------- battery
void readBattery() {
#if defined(PIN_VBAT) && defined(VBAT_ENABLE)
  uint32_t sum = 0;
  for (int i = 0; i < 4; i++) sum += analogRead(PIN_VBAT);
  // 3.0 V reference, 12 bit, 1M/510k divider on the XIAO. Check once against a multimeter.
  battMv = (uint16_t)((sum / 4) * 3000UL / 4096UL * 1510UL / 510UL);
#endif
}
uint8_t battByte() {
  if (battMv < 2000) return 0;
  uint32_t v = (battMv - 2000) / 10;
  return v > 254 ? 254 : v;
}

// ---------------------------------------------------------------- config sector
void saveConfig() {
  cfg.magic = CONFIG_MAGIC;
  flash.eraseSector(CONFIG_ADDR / SECTOR_BYTES);
  flash.writeBuffer(CONFIG_ADDR, (uint8_t*)&cfg, sizeof(cfg));
}
void setLocation(const char* s) {
  memset(cfg.location, 0, sizeof(cfg.location));
  strncpy(cfg.location, s, sizeof(cfg.location) - 1);
  saveConfig();
  locChar.write(cfg.location, strlen(cfg.location));
}

// ---------------------------------------------------------------- IMU with FIFO
bool imuWrite(uint8_t reg, uint8_t v) { return imu.writeRegister(reg, v) == 0; }

bool startImu() {
  if (imu.begin() != 0) return false;
  bool ok = true;
  ok &= imuWrite(0x12, 0x44);   // CTRL3_C: BDU, auto-increment
  ok &= imuWrite(0x10, 0x44);   // CTRL1_XL: 104 Hz, +-16 g
  ok &= imuWrite(0x11, 0x4C);   // CTRL2_G: 104 Hz, 2000 dps
  ok &= imuWrite(0x0A, 0x00);   // FIFO_CTRL5: bypass (clears FIFO)
  ok &= imuWrite(0x06, 0x00);   // FIFO_CTRL1: threshold unused
  ok &= imuWrite(0x07, 0x00);   // FIFO_CTRL2
  ok &= imuWrite(0x08, 0x09);   // FIFO_CTRL3: gyro + accel in FIFO, no decimation
  ok &= imuWrite(0x09, 0x00);   // FIFO_CTRL4
  ok &= imuWrite(0x0A, 0x26);   // FIFO_CTRL5: FIFO ODR 104 Hz, continuous mode
  return ok;
}

bool readWord(int16_t& w) {
  uint8_t b[2];
  if (imu.readRegisterRegion(b, 0x3E, 2) != 0) return false;   // FIFO_DATA_OUT_L/H
  w = (int16_t)(b[0] | (b[1] << 8));
  return true;
}

void writeRecord();

void addSample(const int16_t v[6]) {
  if (curN == 0) {
    cur.firstSample = sampleCount;
    cur.session = session;
    cur.flags = (overrunFlag ? 1 : 0) | (sampleCount == 0 ? 2 : 0);
    cur.batt = battByte();
    overrunFlag = false;
  }
  memcpy(cur.s[curN], v, 12);
  curN++;
  sampleCount++;
  if (curN == SAMPLES_PER_REC) { writeRecord(); curN = 0; }
}

void pollImu() {
  uint8_t st[4];
  if (imu.readRegisterRegion(st, 0x3A, 4) != 0) { lastFifoStatusErr++; return; }   // FIFO_STATUS1..4
  uint16_t words   = ((st[1] & 0x07) << 8) | st[0];
  lastFifoWords = words;
  uint16_t pattern = ((st[3] & 0x03) << 8) | st[2];
  if (st[1] & 0x40) { overrunFlag = true; if (overruns < 0xFFFF) overruns++; }
  int16_t w;
  while (pattern != 0 && words > 0) {          // realign to gyro X
    if (!readWord(w)) return;
    words--; pattern = (pattern + 1) % 6;
  }
  int16_t v[6];
  while (words >= 6) {
    for (int i = 0; i < 6; i++) if (!readWord(v[i])) return;
    words -= 6;
    addSample(v);
  }
}

// ---------------------------------------------------------------- ring buffer
void writeRecord() {
  uint32_t idx = ringIndex(recCount);
  if (idx % RECS_PER_SECTOR == 0) flash.eraseSector(idx / RECS_PER_SECTOR);
  flash.writeBuffer(idx * REC_BYTES, (uint8_t*)&cur, REC_BYTES);
  recCount++;
  // Once the ring wraps, the oldest records of this session are gone.
  if (recCount > RING_RECS - RECS_PER_SECTOR) {
    uint32_t minK = recCount - (RING_RECS - RECS_PER_SECTOR);
    if (ackK < minK) ackK = minK;
    if (sendK < ackK) sendK = ackK;
  }
}

// Find where the last session stopped writing; start the new session after it.
void findRingHead() {
  bool any = false;
  uint16_t bestS = 0; uint32_t bestSample = 0, bestIdx = 0;
  for (uint32_t i = 0; i < RING_RECS; i++) {
    uint8_t h[6];
    flash.readBuffer(i * REC_BYTES, h, 6);
    uint32_t smp = h[0] | (h[1] << 8) | (h[2] << 16) | ((uint32_t)h[3] << 24);
    uint16_t s = h[4] | (h[5] << 8);
    if (s == 0 || s == 0xFFFF) continue;
    if (!any || s > bestS || (s == bestS && smp > bestSample)) {
      any = true; bestS = s; bestSample = smp; bestIdx = i;
    }
  }
  if (!any) { session = 1; sessStart = 0; return; }
  session = (bestS >= 0xFFFE) ? 1 : bestS + 1;
  sessStart = (bestIdx + 1) % RING_RECS;
  // The slot must be erased; if not (interrupted write), jump to the next sector.
  uint8_t h[6];
  flash.readBuffer(sessStart * REC_BYTES, h, 6);
  if ((h[4] | (h[5] << 8)) != 0xFFFF)
    sessStart = ((sessStart / RECS_PER_SECTOR + 1) % RING_SECTORS) * RECS_PER_SECTOR;
}

// ---------------------------------------------------------------- BLE
void onCtrlWrite(uint16_t, BLECharacteristic*, uint8_t* d, uint16_t len) {
  if (len >= 7 && d[0] == 0x01) {                 // ACK: u16 session, u32 nextSample
    pendAckSession = d[1] | (d[2] << 8);
    pendAckSample  = d[3] | (d[4] << 8) | (d[5] << 16) | ((uint32_t)d[6] << 24);
    pendAck = true;
  } else if (len >= 1 && d[0] == 0x02) {          // REWIND: resend from last ACK
    pendRewind = true;
  }
}
void onLocWrite(uint16_t, BLECharacteristic*, uint8_t* d, uint16_t len) {
  if (len > 15) len = 15;
  memcpy(pendLocBuf, d, len); pendLocBuf[len] = 0;
  pendLoc = true;
}
void onConnect(uint16_t conn) {
  BLEConnection* c = Bluefruit.Connection(conn);
  c->requestPHY();
  c->requestDataLengthUpdate();
  c->requestMtuExchange(247);
  pendRewind = true;                              // resend anything not ACKed
}
void onDisconnect(uint16_t, uint8_t) {}

void startBle() {
  Bluefruit.configPrphBandwidth(BANDWIDTH_MAX);
  Bluefruit.begin();
  Bluefruit.setTxPower(4);                        // body blocks 2.4 GHz; use the max
  char name[16];
  snprintf(name, sizeof(name), "IMU-%04X", (uint16_t)(NRF_FICR->DEVICEADDR[0] & 0xFFFF));
  Bluefruit.setName(name);
  Bluefruit.Periph.setConnInterval(12, 24);       // 15-30 ms
  Bluefruit.Periph.setConnectCallback(onConnect);
  Bluefruit.Periph.setDisconnectCallback(onDisconnect);

  svc.begin();
  dataChar.setProperties(CHR_PROPS_NOTIFY);
  dataChar.setPermission(SECMODE_OPEN, SECMODE_NO_ACCESS);
  dataChar.setFixedLen(REC_BYTES);
  dataChar.begin();

  ctrlChar.setProperties(CHR_PROPS_WRITE | CHR_PROPS_WRITE_WO_RESP);
  ctrlChar.setPermission(SECMODE_NO_ACCESS, SECMODE_OPEN);
  ctrlChar.setMaxLen(16);
  ctrlChar.setWriteCallback(onCtrlWrite);
  ctrlChar.begin();

  statChar.setProperties(CHR_PROPS_READ | CHR_PROPS_NOTIFY);
  statChar.setPermission(SECMODE_OPEN, SECMODE_NO_ACCESS);
  statChar.setFixedLen(16);
  statChar.begin();

  locChar.setProperties(CHR_PROPS_READ | CHR_PROPS_WRITE);
  locChar.setPermission(SECMODE_OPEN, SECMODE_OPEN);
  locChar.setMaxLen(16);
  locChar.setWriteCallback(onLocWrite);
  locChar.begin();
  locChar.write(cfg.location, strlen(cfg.location));

  Bluefruit.Advertising.addFlags(BLE_GAP_ADV_FLAGS_LE_ONLY_GENERAL_DISC_MODE);
  Bluefruit.Advertising.addTxPower();
  Bluefruit.Advertising.addService(svc);
  Bluefruit.ScanResponse.addName();
  Bluefruit.Advertising.restartOnDisconnect(true);
  Bluefruit.Advertising.setInterval(160, 480);    // 100-300 ms
  Bluefruit.Advertising.setFastTimeout(30);
  Bluefruit.Advertising.start(0);
}

void updateStatus() {
  uint8_t b[16] = {0};
  memcpy(b + 0, &session, 2);
  memcpy(b + 2, &recCount, 4);
  memcpy(b + 6, &ackK, 4);
  memcpy(b + 10, &battMv, 2);
  memcpy(b + 12, &overruns, 2);
  b[14] = FW_VERSION;
  statChar.write(b, 16);
  if (Bluefruit.connected() && statChar.notifyEnabled()) statChar.notify(b, 16);
}

void applyPending() {
  if (pendAck) {
    pendAck = false;
    if (pendAckSession == session && pendAckSample % SAMPLES_PER_REC == 0) {
      uint32_t k = pendAckSample / SAMPLES_PER_REC;
      if (k > ackK && k <= recCount) ackK = k;
      if (sendK < ackK) sendK = ackK;
    }
  }
  if (pendRewind) { pendRewind = false; sendK = ackK; }
  if (pendLoc) { pendLoc = false; setLocation(pendLocBuf); }
}

void pumpBle() {
  if (!Bluefruit.connected() || !dataChar.notifyEnabled()) return;
  for (int i = 0; i < 6 && sendK < recCount; i++) {
    Record r;
    flash.readBuffer(ringIndex(sendK) * REC_BYTES, (uint8_t*)&r, REC_BYTES);
    if (!dataChar.notify(&r, REC_BYTES)) break;   // TX queue full: try next loop
    sendK++;
  }
}

// ---------------------------------------------------------------- USB serial
void printInfo() {
  Serial.printf("IMU stream node fw %d  name IMU-%04X  location '%s'\n", FW_VERSION,
                (uint16_t)(NRF_FICR->DEVICEADDR[0] & 0xFFFF), cfg.location);
  Serial.printf("Flash: %s   IMU: %s   battery %u mV\n", okFlash ? "OK" : "ERROR", okImu ? "OK" : "ERROR", battMv);
  Serial.printf("Session %u: %lu samples, %lu records, phone has %lu, sent %lu, FIFO overruns %u\n",
                session, sampleCount, recCount, ackK, sendK, overruns);
  Serial.printf("Ring holds %lu records = %.1f min at 104 Hz\n", RING_RECS, RING_RECS * 10 / 104.0 / 60.0);
  Serial.printf("BLE: %s\n", Bluefruit.connected() ? "connected" : "advertising");
}

void dumpCsv() {
  // Oldest first: start just after this session's write position and go once round the ring.
  Serial.println("BEGIN");
  Serial.println("session,sample,gx_raw,gy_raw,gz_raw,ax_raw,ay_raw,az_raw");
  uint32_t start = ringIndex(recCount);
  Record r;
  for (uint32_t n = 0; n < RING_RECS; n++) {
    uint32_t i = (start + n) % RING_RECS;
    flash.readBuffer(i * REC_BYTES, (uint8_t*)&r, REC_BYTES);
    if (r.session == 0 || r.session == 0xFFFF) continue;
    for (int j = 0; j < SAMPLES_PER_REC; j++)
      Serial.printf("%u,%lu,%d,%d,%d,%d,%d,%d\n", r.session, r.firstSample + j,
                    r.s[j][0], r.s[j][1], r.s[j][2], r.s[j][3], r.s[j][4], r.s[j][5]);
  }
  Serial.println("END");
  Serial.flush();
}

void handleSerial() {
  if (!Serial.available()) return;
  char c = Serial.read();
  if (c == 'i') printInfo();
  else if (c == 'd') { if (okFlash) dumpCsv(); else Serial.println("BEGIN\nEND"); delay(200); NVIC_SystemReset(); }
  else if (c == 'E') {
    if (!okFlash) { Serial.println("ERASE FAILED"); return; }
    Config keep = cfg;
    flash.eraseChip();
    cfg = keep; saveConfig();
    Serial.println("ERASED"); Serial.flush(); delay(200);
    NVIC_SystemReset();
  } else if (c == 'L') {
    String s = Serial.readStringUntil('\n'); s.trim();
    setLocation(s.c_str());
    Serial.printf("Location set to '%s'\n", cfg.location);
  }
}

// ---------------------------------------------------------------- setup / loop
void setup() {
  pinMode(LED_RED, OUTPUT); pinMode(LED_GREEN, OUTPUT); pinMode(LED_BLUE, OUTPUT);
  led(false, false, false);
#if defined(VBAT_ENABLE)
  pinMode(VBAT_ENABLE, OUTPUT); digitalWrite(VBAT_ENABLE, LOW);   // keep LOW (protects P0.31 while charging)
#endif
  analogReference(AR_INTERNAL_3_0);
  analogReadResolution(12);
  Serial.begin(115200);
  for (uint32_t t0 = millis(); !Serial && millis() - t0 < 3000; ) delay(10);   // give Serial Monitor a moment
  DBG("\n[boot] fw %d\n", FW_VERSION);

  okFlash = startFlash();
  DBG("[boot] flash %s\n", okFlash ? "OK" : "ERROR");
  memset(&cfg, 0, sizeof(cfg));
  if (okFlash) {
    flash.readBuffer(CONFIG_ADDR, (uint8_t*)&cfg, sizeof(cfg));
    if (cfg.magic != CONFIG_MAGIC) {
      // First boot with this firmware (flash may hold old logger blocks): format.
      led(true, false, true);
      DBG("[boot] first boot: erasing flash (up to ~30 s)\n");
      flash.eraseChip();
      memset(&cfg, 0, sizeof(cfg));
      strcpy(cfg.location, "unset");
      saveConfig();
    }
    cfg.location[15] = 0;
    DBG("[boot] scanning ring buffer...\n");
    findRingHead();
    DBG("[boot] session %u starts at record %lu, location '%s'\n", session, sessStart, cfg.location);
  }
  Wire.begin();
  Wire.setClock(400000);
  okImu = startImu();
  DBG("[boot] imu %s\n", okImu ? "OK" : "ERROR");
  readBattery();
  startBle();
  DBG("[boot] ble advertising, entering loop\n");
  if (!okFlash || !okImu) led(true, false, false);
}

void loop() {
  static uint32_t lastStatus = 0, lastBatt = 0, lastBlink = 0;
  uint32_t now = millis();

  handleSerial();
  if (!okFlash || !okImu) { delay(50); return; }    // solid red; 'i' still works

  pollImu();
  applyPending();
  pumpBle();

  if (now - lastBatt > 5000)   { lastBatt = now; readBattery(); }
  if (now - lastStatus > 2000) {
    lastStatus = now; updateStatus();
    DBG("[hb] t=%lus samples=%lu recs=%lu fifoWords=%u statusErr=%lu ovr=%u ble=%s notify=%s sent=%lu acked=%lu batt=%umV\n",
        now / 1000, sampleCount, recCount, lastFifoWords, lastFifoStatusErr, overruns,
        Bluefruit.connected() ? "conn" : "adv", dataChar.notifyEnabled() ? "on" : "off", sendK, ackK, battMv);
  }
  if (now - lastBlink > 3000) {                       // green = connected, blue = waiting for phone
    lastBlink = now;
    bool conn = Bluefruit.connected();
    led(false, conn, !conn); delay(20); led(false, false, false);
  }
  delay(4);                                           // yield to the BLE stack
}
