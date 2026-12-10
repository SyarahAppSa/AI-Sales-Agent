from PIL import Image, ImageDraw, ImageFont, ImageFilter
src = Image.open("/tmp/claude-0/-home-user-ai-sales-agent/2625e73b-abca-5974-ba27-cdb948db0f02/images/50.webp").convert("RGB")
W = 1200
H = int(src.height * W / src.width)   # ~862? no -> 941*1200/1672
base = src.resize((W, H), Image.LANCZOS)
d = ImageDraw.Draw(base, "RGBA")
FB="/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf"
FR="/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf"
def f(p,s): return ImageFont.truetype(p,s)
gold=(245,197,24); white=(255,255,255); soft=(226,221,240); deep=(30,11,63)

# تدرّج سفلي بنفسجي للنص
band = int(H*0.26)
grad = Image.new("RGBA",(W,band),(0,0,0,0)); gd=ImageDraw.Draw(grad)
for i in range(band):
    a=int(215*(i/band)**1.3)
    gd.line([(0,i),(W,i)], fill=(deep[0],deep[1],deep[2],a))
base.paste(grad,(0,H-band),grad)

# العلامة أسفل يسار
d.text((54, H-116), "SYARAH APP", font=f(FB,56), fill=white)
d.text((56, H-50), "Smart Fuel Management  •  Fleet of every size", font=f(FR,28), fill=soft)

# شارة الخصم أعلى يمين داخل حبّة بنفسجية شبه شفافة
pad=24
off="50% OFF"; yr="NEW YEAR 2027"
w1=d.textlength(off, font=f(FB,58)); w2=d.textlength(yr, font=f(FB,30))
pw=int(max(w1,w2))+pad*2; ph=58+30+pad*2+8
px=W-40-pw; py=36
pill=Image.new("RGBA",(pw,ph),(0,0,0,0)); pd=ImageDraw.Draw(pill)
pd.rounded_rectangle([0,0,pw,ph], radius=28, fill=(30,11,63,200))
base.paste(pill,(px,py),pill)
d.text((px+pad, py+pad-4), off, font=f(FB,58), fill=gold)
d.text((px+pad, py+pad+58), yr, font=f(FB,30), fill=white)

# خط تمييز سماوي سفلي
d.rectangle([0,H-6,W,H], fill=(34,211,238))

base.save("banner_photo.jpg", quality=88)
print("saved", base.size)
