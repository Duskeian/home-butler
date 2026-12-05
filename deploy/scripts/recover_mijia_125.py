"""Recover the four-segment #125 fixture in a caller-owned private temp directory.

Input is the original vendor playlist. This historical probe leaves the door
service and clips untouched, and its output must remain inside the container.
"""
import subprocess
from urllib.parse import urlsplit

flags = ['-protocol_whitelist', 'file,http,https,tcp,tls,crypto',
         '-allowed_extensions', 'ALL', '-allowed_segment_extensions', 'ALL',
         '-extension_picky', '0']

def restore(raw, folder):
    tags, segments = [], []
    duration = None
    for line in raw.splitlines():
        if line.startswith(('#EXTM3U','#EXT-X-VERSION:','#EXT-X-KEY:','#EXT-X-TARGETDURATION:')):
            tags.append(line)
        elif line.startswith('#EXTINF:'):
            duration = line
        elif line and not line.startswith('#') and duration:
            if urlsplit(line).scheme != 'https':
                raise ValueError('expected HTTPS segment')
            segments.append((duration,line))
            duration = None
    if len(segments) != 4:
        raise ValueError('expected four historical segments')
    for index,(duration,uri) in enumerate(segments):
        playlist=folder/'segment.m3u8'
        playlist.write_text('\n'.join(tags+[f'#EXT-X-MEDIA-SEQUENCE:{index}',duration,uri,'#EXT-X-ENDLIST','']))
        cmd=['ffmpeg','-nostdin','-v','error','-xerror',*flags,'-i',str(playlist),'-map','0:v:0','-an','-vf','scale=640:360,setsar=1','-c:v','libx264','-preset','ultrafast',str(folder/f'{index}.mp4')]
        if subprocess.run(cmd,capture_output=True,timeout=25).returncode:
            raise RuntimeError(f'segment {index+1} failed')
    concat=folder/'segments.txt'
    concat.write_text(''.join(f"file '{i}.mp4'\n" for i in range(len(segments))))
    out=folder/'mijia.mp4'
    subprocess.run(['ffmpeg','-nostdin','-v','error','-f','concat','-safe','1','-i',str(concat),'-c','copy',str(out)],capture_output=True,timeout=15,check=True)
    print('recovered_duration_seconds',subprocess.check_output(['ffprobe','-v','error','-show_entries','format=duration','-of','csv=p=0',str(out)]).decode().strip(),flush=True)
    return out


