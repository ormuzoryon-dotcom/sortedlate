import io
import os
import secrets
import time
from collections import defaultdict
from threading import Lock
from flask import Blueprint, request, jsonify, send_file
from google import genai
from google.genai import types
from PIL import Image, ImageDraw, ImageFont

gems = Blueprint('gems', __name__)
SESSIONS = {}
LOCK = Lock()
THEMES = {
 'victorian_christmas': ('A refined Victorian Christmas portrait in a candlelit London parlour.', 'Formal portrait by a decorated Christmas tree.', 'Group beside a Victorian carriage in falling snow.'),
 'winter_wonderland': ('Photorealistic winter holiday portrait in a snowy alpine setting.', 'Lantern-lit pine forest at dusk.', 'Warmly lit alpine cabin porch.'),
 'christmas_pets': ('Heartwarming Christmas portrait with pets prominent and their markings preserved.', 'Beside a decorated tree and presents.', 'Beside a festive wooden sleigh and fireplace.'),
 'christmas_blockbuster': ('Cinematic Christmas movie poster illustration, no typography.', 'Heroic rooftop winter adventure.', 'Cheerful snowy-town romantic comedy.'),
}

def enabled():
    return os.getenv('SPECIAL_GEMS_ENABLED') == '1'
def compose(master, headline, subtext):
    image = master.copy().convert('RGB')
    draw = ImageDraw.Draw(image)
    w, h = image.size

    font_size = max(18, h // 35)

    try:
        font = ImageFont.truetype(
            '/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf',
            font_size
        )
    except OSError:
        font = ImageFont.load_default(size=font_size)

    for i, text in enumerate((headline, subtext)):
        if not text:
            continue

        if len(text) > 75:
            text = text[:75]

        y = int(h * (.81 + i * .07))
        box = draw.textbbox((0, 0), text, font=font)
        x = max(10, (w - (box[2] - box[0])) // 2)

        draw.text(
            (x, y),
            text,
            font=font,
            fill='white',
            stroke_width=3,
            stroke_fill='#18202c'
        )

    for y in range(h // 8, h, h // 4):
        draw.text(
            (w // 8, y),
            'SORTEDLATE PREVIEW',
            font=font,
            fill='#ffffff',
            stroke_width=1,
            stroke_fill='#555555'
        )

    out = io.BytesIO()
    image.save(out, 'JPEG', quality=80)
    return out.getvalue()

        draw.text((w//8,y),'SORTEDLATE PREVIEW',font=font,fill='#ffffff',stroke_width=1,stroke_fill='#555555')
    out=io.BytesIO(); image.save(out,'JPEG',quality=80); return out.getvalue()

def get_session(token):
    with LOCK:
        session=SESSIONS.get(token)
        if session and time.time()-session['created']<2700: return session
    return None

@gems.get('/special-gems')
def page():
    from flask import send_from_directory
    if not enabled(): return jsonify(error='Prototype disabled'),404
    return send_from_directory('.', 'special-gems.html')

@gems.post('/api/gems/previews')
def previews():
    if not enabled(): return jsonify(error='Prototype disabled'),404
    files=request.files.getlist('photos')
    theme=request.form.get('theme','')
    if theme not in THEMES or not 1<=len(files)<=4:
        return jsonify(error='Choose a theme and upload 1 to 4 photographs'),400
    labels=request.form.getlist('labels')
    if len(labels)!=len(files): return jsonify(error='Provide one subject description per photo'),400
    if any(len(x)>100 for x in labels): return jsonify(error='Subject label too long'),400
    images=[]
    for f in files:
        raw=f.read(5*1024*1024+1)
        if len(raw)>5*1024*1024: return jsonify(error='Each photo must be 5 MB or less'),400
        try:
            image=Image.open(io.BytesIO(raw)); image.verify()
            image=Image.open(io.BytesIO(raw)).convert('RGB'); image.thumbnail((1536,1536))
            buf=io.BytesIO(); image.save(buf,'JPEG',quality=88)
            images.append(buf.getvalue())
        except Exception: return jsonify(error='Invalid photo'),400
    token=secrets.token_urlsafe(24)
    base, a, b=THEMES[theme]
    manifest='\n'.join(f'Image {i}: {label}' for i,label in enumerate(labels,1))
    prompt=('Preserve distinct identities and pet markings from the reference images. '
      'A reference photo may contain more than one subject. Do not invent extra people or animals. '
      'No text, letters, watermarks or logos. Vertical 3:4. '+base+'\n'+manifest)
    try:
        client=genai.Client(enterprise=True,project=os.environ['GOOGLE_CLOUD_PROJECT'],location=os.getenv('GOOGLE_CLOUD_LOCATION','global'))
        masters={}
        for variant, scene in (('v1',a),('v2',b)):
            parts=[prompt+'\n'+scene]+[types.Part.from_bytes(data=x,mime_type='image/jpeg') for x in images]
            result=client.models.generate_content(model='gemini-3.1-flash-image',contents=parts,
              config=types.GenerateContentConfig(response_modalities=['IMAGE'],temperature=0.15,
                image_config=types.ImageConfig(aspect_ratio='3:4',image_size='1K')))
            blob=next((part.inline_data.data for part in result.candidates[0].content.parts if part.inline_data),None)
            if not blob: raise ValueError('No image returned')
            masters[variant]=Image.open(io.BytesIO(blob)).convert('RGB')
        with LOCK:
            if len(SESSIONS)>100: SESSIONS.clear()
            SESSIONS[token]={'created':time.time(),'masters':masters,'headline':'Merry Christmas','subtext':'','selected':'v1'}
        return jsonify(session_id=token,variants={v:f'/api/gems/preview/{token}/{v}' for v in masters})
    except Exception:
        gems.logger.exception('Image generation failed') if hasattr(gems,'logger') else None
        return jsonify(error='Image generation unavailable; check Cloud Run logs'),503

@gems.post('/api/gems/update')
def update():
    if not enabled(): return jsonify(error='Prototype disabled'),404
    data=request.get_json(silent=True) or {}
    s=get_session(data.get('session_id',''))
    if not s: return jsonify(error='Session expired'),404
    v=data.get('selected_variant',s['selected'])
    if v not in ('v1','v2'): return jsonify(error='Invalid variation'),400
    for key,limit in (('headline',75),('subtext',75)):
        val=data.get(key,s[key]);
        if not isinstance(val,str) or len(val)>limit: return jsonify(error='Invalid greeting'),400
        s[key]=val
    s['selected']=v
    return jsonify(preview_url=f"/api/gems/preview/{data['session_id']}/{v}?t={int(time.time())}")

@gems.get('/api/gems/preview/<token>/<variant>')
def preview(token,variant):
    if not enabled(): return jsonify(error='Prototype disabled'),404
    s=get_session(token)
    if not s or variant not in s['masters']: return jsonify(error='Preview not found'),404
    return send_file(io.BytesIO(compose(s['masters'][variant],s['headline'],s['subtext'])),mimetype='image/jpeg')
