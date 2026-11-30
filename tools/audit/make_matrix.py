import json, pathlib, re, hashlib, struct
root=pathlib.Path('scratch/fv01/firmware-analysis')
labels=['FV01_V02.07b01_debug','aidlux_docs_aibox-6490_FV01_SDK_V01.11b01_debug-20240411','T01_LE_V01.02b01_debug','aidlux_docs_aibox-6490_T01_LA_V01.12b01_20260122_user','FV01_A13_V01.10b01_2024070511_user']
out=[]
for lab in labels:
 d=root/lab
 row={'label':lab,'files':{},'kernel':{},'dtbo':{},'partitions':{}}
 for pat in ['*boot.img','*boot.img.kernel','*boot.img.config','Image','Image.config','vmlinux.config','dtb.bin','dtbo.img','system.img','kernel-modules.tgz','contents.xml']:
  for p in d.glob(pat): row['files'][p.name]={'bytes':p.stat().st_size,'sha256':hashlib.sha256(p.read_bytes()).hexdigest()}
 for p in d.glob('*.config'):
  txt=p.read_text(errors='ignore'); m=re.findall(r'^Linux version[^\n]*',txt,re.M); row['kernel'][p.name]=m[:1]
 for p in d.glob('*.img.kernel'):
  txt=p.read_bytes(); row['kernel'][p.name]={'bytes':len(txt),'gzip':txt[:3]==b'\x1f\x8b\x08'}
 dtbo=d/'dtbo.img'
 if dtbo.exists():
  b=dtbo.read_bytes(); magic,total,hdr,esz,count,off,pages,version=struct.unpack_from('>8I',b,0); row['dtbo']={'total_size':total,'header_size':hdr,'entry_count':count,'entry_size':esz,'entries_offset':off,'page_size':pages,'version':version}
  entries=[]
  for i in range(count):
   sz,ofs,*rest=struct.unpack_from('>8I',b,off+i*esz); entries.append({'index':i,'size':sz,'offset':ofs})
  row['dtbo']['entries']=entries
 for p in d.glob('rawprogram*.xml'):
  txt=p.read_text(errors='ignore'); labs=re.findall(r'label="([^"]+)"',txt); imgs=re.findall(r'filename="([^"]+)"',txt); row['partitions'][p.name]={'labels':sorted(set(labs)),'image_files':sorted(set(x for x in imgs if x))}
 out.append(row)
path=root/'package-matrix.json'; path.write_text(json.dumps(out,ensure_ascii=False,indent=2))
md=['# FV01 刷机包启动链与分区矩阵','', '生成日期：2026-11-01','']
for r in out:
 md += [f"## {r['label']}", '']
 if r['kernel']: md += ['内核相关：', '```json', json.dumps(r['kernel'],ensure_ascii=False,indent=2), '```','']
 md += ['关键文件：']
 for n,v in r['files'].items(): md.append(f"- `{n}`：{v['bytes']} bytes，SHA-256 `{v['sha256']}`")
 if r['dtbo']: md += ['',f"DTBO：{r['dtbo']['entry_count']} entries，entry_size={r['dtbo']['entry_size']}，page_size={r['dtbo']['page_size']}，total_size={r['dtbo']['total_size']}"]
 for n,v in r['partitions'].items():
  if n in ['rawprogram0.xml','rawprogram_unsparse0.xml','rawprogram4.xml']:
   md += [f"- `{n}` labels: {', '.join(v['labels'])}"]
 md += ['']
(root/'package-matrix.md').write_text('\n'.join(md),encoding='utf-8')
print(path, root/'package-matrix.md')
