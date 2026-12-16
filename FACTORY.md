# FACTORY.md

Factory ini memakai tiga kursi coding-agent yang bekerja bergantian:

1. Perencana memecah tugas menjadi langkah kecil yang bisa diuji.
2. Pembangun mengerjakan satu langkah, lalu menyerahkan hasilnya beserta cara memeriksanya.
3. Pemeriksa menjalankan pemeriksaan, melaporkan lulus atau gagal dengan bukti, dan mengembalikan yang gagal ke Pembangun.

Aturan serah-terima:
- Setiap serah-terima menyebut apa yang selesai, apa yang belum, dan bukti pemeriksaannya.
- Tidak ada kursi yang menyatakan selesai tanpa bukti.
- Mandat bersifat generik dan bisa dipakai ulang untuk proyek lain.
