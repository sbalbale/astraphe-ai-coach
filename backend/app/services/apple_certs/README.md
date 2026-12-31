# Apple root certificate

`AppleRootCA-G3.cer` (DER) is Apple Root CA - G3, from
https://www.apple.com/certificateauthority/. It anchors the certificate chain (`x5c`) of
every StoreKit 2 signed transaction, signed renewal info and App Store Server
Notification v2 (`services/apple_jws.py`).

SHA-256 fingerprint (checked at import time):
`63:34:3A:BF:B8:9A:6A:03:EB:B5:7E:9B:3F:5F:A7:BE:7C:4F:5C:75:6F:30:17:B3:A8:C4:88:C3:65:3E:91:79`

Valid until 2039-04-30. Replace it only with a certificate downloaded from that Apple
page, and update the fingerprint in `apple_jws.py`.
