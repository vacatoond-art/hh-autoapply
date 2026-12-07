"""Рисует icon.ico для exe (запускается при сборке). Нужен Pillow."""
from PIL import Image, ImageDraw, ImageFont

S = 256
im = Image.new("RGBA", (S, S), (0, 0, 0, 0))
d = ImageDraw.Draw(im)
d.rounded_rectangle((8, 8, S - 8, S - 8), radius=56, fill=(59, 91, 219, 255))
font = None
for name in ("arialbd.ttf", "segoeuib.ttf", "DejaVuSans-Bold.ttf"):
    try:
        font = ImageFont.truetype(name, 110)
        break
    except OSError:
        pass
d.text((S / 2, S / 2), "АО", font=font or ImageFont.load_default(), fill="white", anchor="mm")
d.ellipse((168, 168, 236, 236), fill=(46, 184, 92, 255), outline="white", width=8)
d.line((184, 204, 198, 218, 222, 186), fill="white", width=10, joint="curve")
im.save("icon.ico", sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
print("icon.ico готов")
