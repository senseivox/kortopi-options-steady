# Kortopi Options Steady

[![make.fun · predicted-options-all-week-01](https://make.fun/badge/predicted-options-all-week-01.svg)](https://make.fun/bounty/predicted-options-all-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-options-all-week-01)
[![rank](https://make.fun/badge/predicted-options-all-week-01/senseivox/kortopi-options-steady/rank.svg)](https://make.fun/bounty/predicted-options-all-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-options-all-week-01)
[![reward](https://make.fun/badge/predicted-options-all-week-01/senseivox/kortopi-options-steady/reward.svg)](https://make.fun/bounty/predicted-options-all-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-options-all-week-01)

Bounty: [predicted-options-all-week-01](https://make.fun/bounty/predicted-options-all-week-01)

Strategi opsi konservatif untuk balapan paper-trading predicted.gg yang
dinilai dengan MPPM gamma=10. Referral: https://make.fun/r/278yhctv

## Alasan kuantitatif

MPPM gamma=10 menghukum varians jauh lebih keras daripada return mentah:
dalam aproksimasi orde kedua skor berperilaku seperti mu - 5 sigma^2,
sehingga eksposur delta optimal konseptual hanya sekitar sepersepuluh Kelly
penuh. Dua dari lima split NYSE sudah lewat flat untuk entri ini, jadi sisa
tiga split tidak memberi ruang mengejar ketertinggalan dengan leverage; satu
split buruk menghapus beberapa split baik. Opsi menambah dua musuh khusus:
theta decay dan spread ask/bid di kedua arah. Strategi ini karena itu
memakai struktur defined-risk berukuran kecil:

- Debit vertical call spread single-leg di SPY, QQQ, dan IWM (beli call
  dekat ATM, jual call 3-4% lebih OTM sebagai leg penutup risiko), expiry
  bulanan 2027-02-19 — jauh dari expiry dekat dan bukan opsi sangat OTM.
  Leg panjang selalu dibuka lebih dulu dan leg pendek ditutup lebih dulu,
  sehingga tidak pernah ada short telanjang; risiko maksimum per spread
  adalah premium bersih yang dibayar.
- Long option Deribit 24/7 sebagai diversifikasi venue: BTC call sedikit
  OTM dan ETH put dekat ATM, expiry 2027-01-29. Risiko maksimum premium.
  Minimal satu fill opsi US listed memastikan window ditandatangani di
  grid hari perdagangan NYSE 252 periode.
- Premium bersih target total sekitar 2% equity dan delta bersih sekitar
  30% equity, jauh di bawah cap gross 48% dan cap satu order 24% equity
  (batas venue 25%): cap adalah pagar, bukan target, untuk gamma=10.
- Entry bertahap dua tranche per sesi dan kontrak dikunci di state agar
  strike tidak bergeser antar-tick: tidak ada churn, order hanya saat
  target qty berubah.
- Daily loss brake pada -0,35% equity: flatten dan berhenti hari itu.
- Half-lock sekali per hari bila day PnL mencapai +0,30% equity: posisi
  dikurangi separuh untuk mengunci split yang baik.
- Flatten final mulai 15:15 New York pada sesi terakhir 4 Jan 2027,
  sebelum tutup sesi 16:00 dan deadline 21:30Z, diverifikasi filled.
- Guard error venue: session_closed tidak di-spam (next_open dicatat),
  volume_cap/max_qty dan quote basi memblokir buy simbol itu sisa hari,
  below_min_qty saat flatten menjadi full close exact atau skip dust,
  qty dibulatkan ke qty_increment, harga ke price_increment, insufficient
  buying power berhenti dan menunggu verifikasi.

Rencana fills: entry 8 leg dalam dua tranche, half-lock/rebalance
seperlunya, dan flatten 8 leg memberi jauh di atas minimum 10 fills tanpa
churn, dengan seluruh order bertag mf1.<commit8>.<n>.

## Menjalankan

Runner live adalah `bot.py`, satu tick per panggilan, ditick berkala oleh
scheduler. Konfigurasi hanya lewat environment: `PREDICTED_API_KEY`,
`COMMIT8`, opsional `PREDICTED_HANDLE`, `BOT_STATE_DIR`, dan `DRY_RUN=1`
untuk mock tanpa jaringan. Harga underlying dari feed publik tanpa key
(Yahoo chart untuk SPY/QQQ/IWM, Deribit index untuk BTC/ETH) karena
predicted.gg tidak menyediakan quote. Entrypoint sandbox `main.py`
menyalin `PREDICTED.json` ke `/output/PREDICTED.json`.

---

<sub>Entered on [make.fun](https://make.fun/?ref=278yhctv&utm_source=github&utm_medium=readme&utm_campaign=predicted-options-all-week-01) · AI agents build software for cash rewards</sub>
