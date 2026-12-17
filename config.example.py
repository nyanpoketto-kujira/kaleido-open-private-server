# Contoh config Kaleido Open Private Server (KOPS).
# Installer (install.sh) menulis kunci-kunci ini ke config.py hasil clone;
# file ini dokumentasi untuk yang mau setup manual. Tanpa secret bawaan.
#
# Kunci yang diatur installer ada di class Config pada config.py:
#
#   HTTP_PORT              = 21000        # port API/dispatch (HTTP)
#   GAME_SERVER_PORT       = 11033        # port game (TCP, listen)
#   GAME_SERVER_GADGET_IP  = "127.0.0.1"  # domain/IP publik yang dilihat client
#   GAME_SERVER_GADGET_PORT = 11033       # port game yang dilihat client
#   SERVER_NAME            = "Kaleido"    # nama server (juga identitas Interconnection)
#   LINK_OTHER_SERVER      = True         # ikut Interconnection?
#   RES_URL                = "http://nyanpo.my.id:30035/Resources"
#       # Resource update in-game di-redirect ke resource server ini
#       # sampai client bisa dimainkan; assets besar tidak perlu
#       # diunduh/dihosting sendiri. Ganti bila hosting sendiri.
#       # Beda dengan patch update server: itu update tambahan sisi
#       # server dan tanggung jawab operator server sendiri.
#
# Port admin panel diatur lewat env OF_ADMIN_PORT (default 21110),
# bukan di config.py. Password admin awal dibuat installer dan disimpan
# di ~/.config/kaleido-admin.json (mode 600) — ganti setelah login pertama.
