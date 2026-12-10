from PIL import Image, ImageDraw, ImageFont

W, H = 1200, 440
img = Image.new("RGB", (W, H), "#1e0b3f")
d = ImageDraw.Draw(img, "RGBA")

# تدرّج قطري بنفسجي
c0 = (30, 11, 63); c1 = (76, 29, 149); c2 = (124, 58, 237)
for y in range(H):
    t = y / H
    if t < 0.5:
        k = t/0.5; r,g,b = [int(c0[i]+(c1[i]-c0[i])*k) for i in range(3)]
    else:
        k = (t-0.5)/0.5; r,g,b = [int(c1[i]+(c2[i]-c1[i])*k) for i in range(3)]
    d.line([(0,y),(W,y)], fill=(r,g,b))

# دوائر زخرفية ناعمة تملأ الفراغ
d.ellipse([W-260, -160, W+120, 220], fill=(255,255,255,18))
d.ellipse([-120, H-180, 220, H+140], fill=(255,255,255,14))
d.ellipse([W-430, H-120, W-150, H+160], fill=(245,197,24,30))

FB = "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf"
FR = "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf"
def f(path, sz): return ImageFont.truetype(path, sz)

gold = (245, 197, 24)
white = (255, 255, 255)
soft = (221, 214, 243)

# شريط علوي صغير: العلامة
d.text((70, 60), "SYARAH APP", font=f(FB, 46), fill=white)
d.text((72, 118), "Smart Fuel Management for Your Fleet", font=f(FR, 30), fill=soft)

# العنوان الضخم الذي يملأ المنتصف
d.text((70, 196), "50%", font=f(FB, 180), fill=gold)
# OFF بجانبه
off_x = 70 + d.textlength("50%", font=f(FB, 180)) + 30
d.text((off_x, 250), "OFF", font=f(FB, 110), fill=white)

# شارة 2027 أسفل OFF
badge = "NEW YEAR 2027"
bw = d.textlength(badge, font=f(FB, 40))
bx, by = off_x+4, 372
d.rounded_rectangle([bx, by, bx+bw+56, by+58], radius=29, fill=gold)
d.text((bx+28, by+10), badge, font=f(FB, 40), fill=(30,11,63))

# خط تمييز سماوي أسفل الصورة
d.rectangle([0, H-10, W, H], fill=(34, 211, 238))

img.save("banner.png")
print("saved", img.size)
