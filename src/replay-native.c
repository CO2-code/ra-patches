/* Native replay container IO. No launcher, CLR, imported CRT, or scratch game.
 * Client metadata is the existing YRRP envelope; the RA1N body is RA1-specific.
 * All integers in the file are little endian. See tools/replay/NATIVE-FORMAT.md.
 */
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include "replay-native.h"
/* Keep this cdecl SHA implementation separate from the game's existing API. */
#define Sha256_Init NativeReplay_Sha256_Init
#define Sha256_Update NativeReplay_Sha256_Update
#define Sha256_Final NativeReplay_Sha256_Final
#include "Sha256.c"
#include "vendor/miniz/miniz.h"

#define HEADER_SIZE_V2 1312
#define HEADER_SIZE 1360
#define CHAT_LIMIT (64u*1024*1024)
#define SETUP_LIMIT (32u*1024*1024)
#define EVENTS_LIMIT (256u*1024*1024)
#define CHECKS_LIMIT (64u*1024*1024)
#define U32(p) (*(unsigned *)(p))

void *nr_memcpy(void *d, const void *s, size_t n) { unsigned char *a=d; const unsigned char *b=s; while(n--) *a++=*b++; return d; }
void *nr_memset(void *d, int v, size_t n) { unsigned char *a=d; while(n--) *a++=(unsigned char)v; return d; }
void *nr_memmove(void *d, const void *s, size_t n) { unsigned char *a=d; const unsigned char *b=s; if(a>b && a<b+n) { a+=n; b+=n; while(n--) *--a=*--b; } else nr_memcpy(d,s,n); return d; }
int nr_memcmp(const void *a, const void *b, size_t n) { const unsigned char *x=a,*y=b; while(n--) { if(*x!=*y) return *x-*y; x++; y++; } return 0; }
size_t nr_strlen(const char *p) { const char *s=p; while(*p) p++; return p-s; }

typedef struct {
    HANDLE (WINAPI *CreateFileA)(LPCSTR,DWORD,DWORD,LPSECURITY_ATTRIBUTES,DWORD,DWORD,HANDLE);
    HANDLE (WINAPI *CreateFileW)(LPCWSTR,DWORD,DWORD,LPSECURITY_ATTRIBUTES,DWORD,DWORD,HANDLE);
    BOOL (WINAPI *ReadFile)(HANDLE,LPVOID,DWORD,LPDWORD,LPOVERLAPPED);
    BOOL (WINAPI *WriteFile)(HANDLE,LPCVOID,DWORD,LPDWORD,LPOVERLAPPED);
    BOOL (WINAPI *CloseHandle)(HANDLE);
    DWORD (WINAPI *GetFileSize)(HANDLE,LPDWORD);
    DWORD (WINAPI *SetFilePointer)(HANDLE,LONG,PLONG,DWORD);
    HANDLE (WINAPI *GetProcessHeap)(void);
    LPVOID (WINAPI *HeapAlloc)(HANDLE,DWORD,SIZE_T);
    LPVOID (WINAPI *HeapReAlloc)(HANDLE,DWORD,LPVOID,SIZE_T);
    BOOL (WINAPI *HeapFree)(HANDLE,DWORD,LPVOID);
    BOOL (WINAPI *CreateDirectoryW)(LPCWSTR,LPSECURITY_ATTRIBUTES);
    int (WINAPI *MultiByteToWideChar)(UINT,DWORD,LPCCH,int,LPWSTR,int);
    DWORD (WINAPI *GetModuleFileNameW)(HMODULE,LPWSTR,DWORD);
    int (WINAPI *MessageBoxA)(HWND,LPCSTR,LPCSTR,UINT);
    void (WINAPI *GetSystemTime)(LPSYSTEMTIME);
    BOOL (WINAPI *FlushFileBuffers)(HANDLE);
    BOOL (WINAPI *SetEndOfFile)(HANDLE);
    BOOL (WINAPI *DeleteFileA)(LPCSTR);
    void (WINAPI *ExitProcess)(UINT);
} NativeAPI;
static NativeAPI api;
static HANDLE heap;
int NativeReplay_ModeValue;
int NativeReplay_Bound;
int NativeReplay_ClientRequest;
int NativeReplay_ExportWorldState;
int NativeReplay_OilPumpsEnabled;
int NativeReplay_AftermathEnabled;
static int replay_engine_mismatch;
static unsigned replay_mismatch_frame;
static const char *replay_rejection_reason;

typedef struct {
    HANDLE file;
    unsigned char header[HEADER_SIZE];
    unsigned char *events, *checks, *chat;
    unsigned event_size, event_pos, check_size, check_cap, check_pos;
    unsigned chat_size, chat_cap, chat_pos, chat_last_frame;
    int chat_frame_valid;
    unsigned last_frame;
    int failed, closed;
    HANDLE journal;
    unsigned journal_checkpoint_frame;
    int journal_checkpointed;
    tdefl_compressor *compressor;
    CSha256 event_hash;
} ReplayState;
static ReplayState *state;
static int native_chat_valid(const unsigned char *p,unsigned n);
void Replay_Chat_Display(const char *nickname,const char *text,unsigned color);
void ReplayControls_OnInit(void);
void ReplayControls_OnClose(void);
void ReplayControls_CleanupStaleSnapshots(void);
extern int pb_seeking;

static int initialize_api(void) {
    typedef HMODULE (WINAPI *LoadLib)(LPCSTR);
    typedef FARPROC (WINAPI *GetProc)(HMODULE,LPCSTR);
    LoadLib load=*(LoadLib *)0x5E663C;
    GetProc get=*(GetProc *)0x5E65FC;
    HMODULE k=load("kernel32.dll");
#define RESOLVE(name) api.name=(void *)get(k,#name); if(!api.name) return 0
    RESOLVE(CreateFileA); RESOLVE(CreateFileW); RESOLVE(ReadFile); RESOLVE(WriteFile);
    RESOLVE(CloseHandle); RESOLVE(GetFileSize); RESOLVE(SetFilePointer);
    RESOLVE(GetProcessHeap); RESOLVE(HeapAlloc); RESOLVE(HeapReAlloc); RESOLVE(HeapFree);
    RESOLVE(CreateDirectoryW); RESOLVE(MultiByteToWideChar); RESOLVE(GetModuleFileNameW);
    RESOLVE(GetSystemTime); RESOLVE(FlushFileBuffers); RESOLVE(SetEndOfFile); RESOLVE(DeleteFileA);
    RESOLVE(ExitProcess);
#undef RESOLVE
    { HMODULE user=load("user32.dll"); if(user) api.MessageBoxA=(void *)get(user,"MessageBoxA"); }
    heap=api.GetProcessHeap(); return heap!=0;
}
static void *alloc(unsigned n) { return api.HeapAlloc(heap,HEAP_ZERO_MEMORY,n?n:1); }
static void release(void *p) { if(p) api.HeapFree(heap,0,p); }
static void log_line(const char *s) {
    HANDLE f=api.CreateFileA("replay-native.log",GENERIC_WRITE,FILE_SHARE_READ,0,OPEN_ALWAYS,FILE_ATTRIBUTE_NORMAL,0);
    DWORD n; if(f==INVALID_HANDLE_VALUE) return;
    api.SetFilePointer(f,0,0,FILE_END); api.WriteFile(f,s,nr_strlen(s),&n,0);
    api.WriteFile(f,"\r\n",2,&n,0); api.CloseHandle(f);
}
static void number_line(const char *s, unsigned value) {
    char b[96], digits[12]; unsigned n=nr_strlen(s),i=0;
    if(n>70) n=70;
    nr_memcpy(b,s,n);
    do { digits[i++]=(char)('0'+value%10); value/=10; } while(value);
    while(i) b[n++]=digits[--i];
    b[n]=0; log_line(b);
}
static int write_bytes(HANDLE f, const void *p, unsigned n) { DWORD done=0; return api.WriteFile(f,p,n,&done,0) && done==n; }
static int read_bytes(HANDLE f, void *p, unsigned n) { DWORD done=0; return api.ReadFile(f,p,n,&done,0) && done==n; }
static unsigned char *read_handle(HANDLE f, unsigned *n, unsigned limit) {
    DWORD high=0,done=0; unsigned char *p; *n=api.GetFileSize(f,&high);
    if(high || !*n || *n>limit) return 0;
    p=alloc(*n+1); if(!p) return 0;
    if(!api.ReadFile(f,p,*n,&done,0) || done!=*n) { release(p); return 0; } return p;
}
static unsigned char *read_path(const char *path, unsigned *n, unsigned limit) {
    unsigned char *p; HANDLE f=api.CreateFileA(path,GENERIC_READ,FILE_SHARE_READ,0,OPEN_EXISTING,FILE_ATTRIBUTE_NORMAL,0);
    if(f==INVALID_HANDLE_VALUE) return 0;
    p=read_handle(f,n,limit); api.CloseHandle(f); return p;
}
static int write_path(const char *path,const void *p,unsigned n) {
    int ok; HANDLE f=api.CreateFileA(path,GENERIC_WRITE,0,0,CREATE_ALWAYS,FILE_ATTRIBUTE_NORMAL,0);
    if(f==INVALID_HANDLE_VALUE) return 0;
    ok=write_bytes(f,p,n); api.CloseHandle(f); return ok;
}
static unsigned lower(unsigned c) { return c>='A'&&c<='Z'?c+32:c; }
static int equal(const char *s,unsigned n,const char *key) {
    unsigned i; if(n!=nr_strlen(key)) return 0;
    for(i=0;i<n;i++) if(lower((unsigned char)s[i])!=lower((unsigned char)key[i])) return 0;
    return 1;
}
static int ini(const unsigned char *text,const char *section,const char *key,char *out,unsigned cap) {
    const char *p=(const char *)text; int selected=0; out[0]=0;
    while(*p) {
        const char *start=p,*end,*eq,*v; unsigned n;
        while(*p && *p!='\n' && *p!='\r') p++;
        end=p;
        while(*p=='\n'||*p=='\r') p++;
        while(start<end && (*start==' '||*start=='\t')) start++;
        while(end>start && (end[-1]==' '||end[-1]=='\t')) end--;
        if(start==end || *start==';') continue;
        if(*start=='[' && end[-1]==']') { selected=equal(start+1,end-start-2,section); continue; }
        if(!selected) continue;
        for(eq=start;eq<end && *eq!='=';eq++) {}
        if(eq==end) continue;
        v=eq+1; while(eq>start && (eq[-1]==' '||eq[-1]=='\t')) eq--;
        if(!equal(start,eq-start,key)) continue;
        while(v<end && (*v==' '||*v=='\t')) v++;
        n=end-v; if(n>=cap) return 0; nr_memcpy(out,v,n); out[n]=0; return 1;
    } return 0;
}
static int truth(const char *s) { return equal(s,nr_strlen(s),"yes")||equal(s,nr_strlen(s),"true")||equal(s,nr_strlen(s),"1"); }
static unsigned decimal(const char *s) { unsigned n=0; while(*s>='0'&&*s<='9') n=n*10+*s++-'0'; return n; }
static void read_replay_options(const unsigned char *spawn) {
    char value[64];
    NativeReplay_ExportWorldState=ini(spawn,"Settings","EnableWorldStateExport",value,sizeof(value))&&truth(value);
    NativeReplay_OilPumpsEnabled=ini(spawn,"Settings","EnableOilPumps",value,sizeof(value))&&truth(value);
    NativeReplay_AftermathEnabled=ini(spawn,"Settings","Aftermath",value,sizeof(value))&&truth(value);
}
static void show_replay_message(const char *message) {
    if(api.MessageBoxA) api.MessageBoxA(0,message,"CnCNet RA1 Replay",0x10);
}
static int relative(const char *p) {
    const char *s=p; if(!*p || *p=='/' || *p=='\\') return 0;
    while(*p) { if(*p==':' || (unsigned char)*p<32) return 0;
        if(*p=='/'||*p=='\\') { if(p==s || p[-1]=='.' || p[-1]==' ') return 0; s=p+1; } p++; }
    return p>s && p[-1]!='.' && p[-1]!=' ';
}
static HANDLE replay_file(const char *path,int record) {
    wchar_t w[1024]; unsigned i;
    if(!relative(path) || !api.MultiByteToWideChar(CP_UTF8,MB_ERR_INVALID_CHARS,path,-1,w,1024)) return INVALID_HANDLE_VALUE;
    if(record) for(i=0;w[i];i++) if(w[i]=='/'||w[i]=='\\') { wchar_t old=w[i]; w[i]=0; api.CreateDirectoryW(w,0); w[i]=old; }
    return api.CreateFileW(w,record?GENERIC_WRITE:GENERIC_READ,FILE_SHARE_READ,0,record?CREATE_NEW:OPEN_EXISTING,FILE_ATTRIBUTE_NORMAL,0);
}
static void digest(const void *p,unsigned n,unsigned char *out) { CSha256 h; Sha256_Init(&h); Sha256_Update(&h,p,n); Sha256_Final(&h,out); }
static int engine_hash(unsigned char *out) {
    wchar_t *path=alloc(32768u*sizeof(wchar_t));
    wchar_t *extended=0,*open_path;
    unsigned length,n; unsigned char *p; HANDLE f;
    if(!path) return 0;
    length=api.GetModuleFileNameW(0,path,32768);
    if(!length || length>=32767) { release(path); return 0; }
    open_path=path;
    if(length>=MAX_PATH && !(path[0]=='\\\\' && path[1]=='\\\\' && path[2]=='?' && path[3]=='\\\\')) {
        if(path[0]=='\\\\' && path[1]=='\\\\') {
            extended=alloc((length+7u)*sizeof(wchar_t));
            if(extended) {
                nr_memcpy(extended,L"\\\\?\\UNC\\",8*sizeof(wchar_t));
                nr_memcpy(extended+8,path+2,(length-1u)*sizeof(wchar_t));
            }
        } else {
            extended=alloc((length+5u)*sizeof(wchar_t));
            if(extended) {
                nr_memcpy(extended,L"\\\\?\\",4*sizeof(wchar_t));
                nr_memcpy(extended+4,path,(length+1u)*sizeof(wchar_t));
            }
        }
        if(!extended) { release(path); return 0; }
        open_path=extended;
    }
    f=api.CreateFileW(open_path,GENERIC_READ,FILE_SHARE_READ,0,OPEN_EXISTING,FILE_ATTRIBUTE_NORMAL,0);
    release(extended); release(path);
    if(f==INVALID_HANDLE_VALUE) return 0;
    p=read_handle(f,&n,32*1024*1024); api.CloseHandle(f);
    if(!p) return 0;
    digest(p,n,out); release(p); return 1;
}
static int compressed_write(const void *p,int n,void *user) {
    ReplayState *r=user; if(n<0 || !write_bytes(r->file,p,(unsigned)n)) { r->failed=1; return 0; } return 1;
}
static int start_compressor(void) {
    return tdefl_init(state->compressor,compressed_write,state,TDEFL_DEFAULT_MAX_PROBES)==TDEFL_STATUS_OKAY;
}
static int compressed(const void *p,unsigned n,int finish) {
    tdefl_status s=tdefl_compress_buffer(state->compressor,p,n,finish?TDEFL_FINISH:TDEFL_NO_FLUSH);
    return finish?s==TDEFL_STATUS_DONE:s==TDEFL_STATUS_OKAY;
}
static unsigned position(void) { return api.SetFilePointer(state->file,0,0,FILE_CURRENT); }
static int journal_record(unsigned type,const void *data,unsigned size) {
    unsigned record[2];
    if(!state || state->journal==INVALID_HANDLE_VALUE) return 0;
    record[0]=type; record[1]=size;
    return write_bytes(state->journal,record,8) && (!size || write_bytes(state->journal,data,size));
}
static int journal_open(const char *target) {
    unsigned header[3],n=0;
    while(n<1024 && target[n]) n++;
    if(!n || n>=1024) return 0;
    state->journal=api.CreateFileA("native-replay-recovery.journal",GENERIC_READ|GENERIC_WRITE,0,0,CREATE_NEW,FILE_ATTRIBUTE_NORMAL,0);
    if(state->journal==INVALID_HANDLE_VALUE) return 0;
    header[0]=0x314A4152; header[1]=1; header[2]=n;
    if(!write_bytes(state->journal,header,12) || !write_bytes(state->journal,target,n) ||
       !api.FlushFileBuffers(state->journal)) {
        api.CloseHandle(state->journal);
        state->journal=INVALID_HANDLE_VALUE;
        api.DeleteFileA("native-replay-recovery.journal");
        return 0;
    }
    return 1;
}
static int journal_checkpoint(unsigned frame) {
    unsigned checkpoint[4];
    checkpoint[0]=state->event_size;
    checkpoint[1]=state->check_size;
    checkpoint[2]=state->chat_size;
    checkpoint[3]=frame;
    if(!journal_record(4,checkpoint,16) || !api.FlushFileBuffers(state->journal) ||
       !journal_record(5,&frame,4) || !api.FlushFileBuffers(state->journal)) return 0;
    state->journal_checkpoint_frame=frame;
    state->journal_checkpointed=1;
    return 1;
}
static HANDLE open_recovery_target(const char *path) {
    wchar_t wide[1024];
    if(!relative(path) || !api.MultiByteToWideChar(CP_UTF8,MB_ERR_INVALID_CHARS,path,-1,wide,1024)) return INVALID_HANDLE_VALUE;
    return api.CreateFileW(wide,GENERIC_READ|GENERIC_WRITE,FILE_SHARE_READ,0,OPEN_EXISTING,FILE_ATTRIBUTE_NORMAL,0);
}
static int recover_partial_recording(void) {
    HANDLE journal=INVALID_HANDLE_VALUE,target=INVALID_HANDLE_VALUE;
    ReplayState *r=0;
    unsigned journal_size=0,high=0,path_size=0,record_start=0,checkpoint_end=0;
    unsigned event_total=0,check_total=0,chat_total=0,checkpoint[4]={0,0,0,0},pending_checkpoint[4]={0,0,0,0},last_checkpoint[4]={0,0,0,0};
    unsigned event_start=0,header_size=0,target_size=0,record[2],journal_header[3],type,length;
    unsigned char path[1024],buffer[16384];
    int ok=0,pending=0;
    journal=api.CreateFileA("native-replay-recovery.journal",GENERIC_READ,FILE_SHARE_READ,0,OPEN_EXISTING,FILE_ATTRIBUTE_NORMAL,0);
    if(journal==INVALID_HANDLE_VALUE) return 0;
    journal_size=api.GetFileSize(journal,&high);
    if(high || journal_size<12 || !read_bytes(journal,journal_header,12) ||
       journal_header[0]!=0x314A4152 || journal_header[1]!=1 || !journal_header[2] || journal_header[2]>=sizeof(path) ||
       journal_header[2]>journal_size-12) goto done;
    path_size=journal_header[2];
    if(!read_bytes(journal,path,path_size)) goto done;
    {
        unsigned i;
        for(i=0;i<path_size;i++) if(!path[i]) goto done;
    }
    path[path_size]=0;
    if(!relative((const char *)path)) goto done;
    record_start=12+path_size;
    target=open_recovery_target((const char *)path);
    if(target==INVALID_HANDLE_VALUE) goto done;
    {
        unsigned char header[HEADER_SIZE];
        if(api.SetFilePointer(target,0,0,FILE_BEGIN)==INVALID_SET_FILE_POINTER ||
           !read_bytes(target,header,HEADER_SIZE)) goto done;
        header_size=U32(header+8);
        if(header_size!=HEADER_SIZE || U32(header+1096)!=0x4e314152 ||
           U32(header+1100)!=3 || U32(header)!=0x50525259 ||
           U32(header+1108)!=header_size+U32(header+1032)+U32(header+1036) ||
           U32(header+1116)!=U32(header+1108)+U32(header+1112) || !U32(header+1112)) goto done;
        event_start=U32(header+1116);
        high=0;
        target_size=api.GetFileSize(target,&high);
        if(high || target_size<event_start) goto done;
        if(U32(header+1056)&1) {
            api.CloseHandle(target); target=INVALID_HANDLE_VALUE;
            api.CloseHandle(journal); journal=INVALID_HANDLE_VALUE;
            return api.DeleteFileA("native-replay-recovery.journal")?1:-1;
        }
        if(!engine_hash(executable_hash) || nr_memcmp(executable_hash,header+1208,32)) {
            log_line("Interrupted replay recovery requires the original recording executable.");
            goto done;
        }
        r=alloc(sizeof(ReplayState));
        if(!r) goto done;
        nr_memcpy(r->header,header,HEADER_SIZE);
    }
    if(api.SetFilePointer(journal,record_start,0,FILE_BEGIN)==INVALID_SET_FILE_POINTER) goto done;
    while(api.SetFilePointer(journal,0,0,FILE_CURRENT)<journal_size) {
        unsigned current=api.SetFilePointer(journal,0,0,FILE_CURRENT);
        if(current==INVALID_SET_FILE_POINTER || journal_size-current<8 || !read_bytes(journal,record,8)) break;
        type=record[0]; length=record[1];
        if(length>journal_size-current-8) break;
        if(type==1) {
            pending=0;
            if(length>EVENTS_LIMIT-event_total) break;
            event_total+=length;
        } else if(type==2) {
            pending=0;
            if(length!=12 || check_total>CHECKS_LIMIT-12) break;
            check_total+=12;
        } else if(type==3) {
            pending=0;
            if(length<8 || length>CHAT_LIMIT-chat_total) break;
            chat_total+=length;
        } else if(type==4) {
            if(length!=16 || !read_bytes(journal,checkpoint,16)) break;
            pending=checkpoint[0]==event_total && checkpoint[1]==check_total &&
                    checkpoint[2]==chat_total && checkpoint[0]<=EVENTS_LIMIT &&
                    checkpoint[1]<=CHECKS_LIMIT && checkpoint[2]<=CHAT_LIMIT;
            if(pending) nr_memcpy(pending_checkpoint,checkpoint,16);
            continue;
        } else if(type==5) {
            unsigned committed_frame;
            if(length!=4 || !read_bytes(journal,&committed_frame,4)) break;
            if(pending && committed_frame==pending_checkpoint[3]) {
                unsigned end=api.SetFilePointer(journal,0,0,FILE_CURRENT);
                if(end!=INVALID_SET_FILE_POINTER) {
                    checkpoint_end=end;
                    nr_memcpy(last_checkpoint,pending_checkpoint,16);
                }
            }
            pending=0;
            continue;
        } else break;
        if(api.SetFilePointer(journal,(LONG)length,0,FILE_CURRENT)==INVALID_SET_FILE_POINTER) break;
    }
    if(!checkpoint_end || !last_checkpoint[0] || !last_checkpoint[1]) goto done;
    r->file=target; target=INVALID_HANDLE_VALUE;
    r->journal=INVALID_HANDLE_VALUE;
    r->compressor=alloc(sizeof(tdefl_compressor));
    r->checks=alloc(last_checkpoint[1]);
    r->chat=last_checkpoint[2]?alloc(last_checkpoint[2]):0;
    if(!r->compressor || !r->checks || (last_checkpoint[2]&&!r->chat)) goto done;
    r->check_cap=last_checkpoint[1]; r->chat_cap=last_checkpoint[2];
    state=r;
    if(api.SetFilePointer(state->file,(LONG)event_start,0,FILE_BEGIN)==INVALID_SET_FILE_POINTER ||
       !api.SetEndOfFile(state->file) || !start_compressor()) goto done;
    Sha256_Init(&state->event_hash);
    if(api.SetFilePointer(journal,(LONG)record_start,0,FILE_BEGIN)==INVALID_SET_FILE_POINTER) goto done;
    while(api.SetFilePointer(journal,0,0,FILE_CURRENT)<checkpoint_end) {
        unsigned current=api.SetFilePointer(journal,0,0,FILE_CURRENT);
        unsigned consumed=0;
        if(current==INVALID_SET_FILE_POINTER || !read_bytes(journal,record,8)) goto done;
        type=record[0]; length=record[1];
        if(type==1) {
            if(state->event_size>last_checkpoint[0] || length>last_checkpoint[0]-state->event_size) goto done;
            while(consumed<length) {
                unsigned take=length-consumed;
                if(take>sizeof(buffer)) take=sizeof(buffer);
                if(!read_bytes(journal,buffer,take) || !compressed(buffer,take,0)) goto done;
                Sha256_Update(&state->event_hash,buffer,take);
                state->event_size+=take; consumed+=take;
            }
        } else if(type==2) {
            if(length!=12 || state->check_size>last_checkpoint[1] || 12>last_checkpoint[1]-state->check_size ||
               !read_bytes(journal,state->checks+state->check_size,12)) goto done;
            state->check_size+=12;
        } else if(type==3) {
            if(state->chat_size>last_checkpoint[2] || length>last_checkpoint[2]-state->chat_size ||
               !read_bytes(journal,state->chat+state->chat_size,length)) goto done;
            state->chat_size+=length;
        } else if(type==4) {
            if(length!=16 || !read_bytes(journal,checkpoint,16)) goto done;
            continue;
        } else if(type==5) {
            unsigned committed_frame;
            if(length!=4 || !read_bytes(journal,&committed_frame,4)) goto done;
            continue;
        } else goto done;
    }
    if(state->event_size!=last_checkpoint[0] || state->event_size<754 ||
       state->check_size!=last_checkpoint[1] || state->check_size%12 ||
       state->chat_size!=last_checkpoint[2] ||
       (state->chat_size && !native_chat_valid(state->chat,state->chat_size)) ||
       !compressed(0,0,1)) goto done;
    U32(state->header+1120)=position()-event_start;
    U32(state->header+1124)=state->event_size;
    Sha256_Final(&state->event_hash,state->header+1144);
    {
        unsigned start=position();
        U32(state->header+1128)=start;
        if(!start_compressor() || !compressed(state->checks,state->check_size,1)) goto done;
        U32(state->header+1132)=position()-start;
        U32(state->header+1136)=state->check_size;
        digest(state->checks,state->check_size,state->header+1176);
    }
    U32(state->header+1052)=last_checkpoint[3];
    U32(state->header+1304)=position();
    U32(state->header+1308)=0;
    U32(state->header+1312)=state->chat_size;
    if(state->chat_size) {
        unsigned start=position();
        if(!start_compressor() || !compressed(state->chat,state->chat_size,1)) goto done;
        U32(state->header+1308)=position()-start;
    }
    digest(state->chat?state->chat:(const unsigned char *)"",state->chat_size,state->header+1316);
    U32(state->header+1056)=0;
    if(api.SetFilePointer(state->file,0,0,FILE_BEGIN)==INVALID_SET_FILE_POINTER ||
       !write_bytes(state->file,state->header,HEADER_SIZE) ||
       !api.FlushFileBuffers(state->file)) goto done;
    {
        unsigned complete=1;
        if(api.SetFilePointer(state->file,1056,0,FILE_BEGIN)==INVALID_SET_FILE_POINTER ||
           !write_bytes(state->file,&complete,4) ||
           !api.FlushFileBuffers(state->file)) goto done;
    }
    api.CloseHandle(state->file); state->file=INVALID_HANDLE_VALUE;
    api.CloseHandle(journal); journal=INVALID_HANDLE_VALUE;
    if(!api.DeleteFileA("native-replay-recovery.journal")) goto done;
    log_line("Recovered native replay from the last durable checkpoint.");
    number_line("Recovered through frame ",last_checkpoint[3]);
    ok=1;
done:
    if(state==r) state=0;
    if(target!=INVALID_HANDLE_VALUE) api.CloseHandle(target);
    if(journal!=INVALID_HANDLE_VALUE) api.CloseHandle(journal);
    if(r) {
        if(r->file!=0 && r->file!=INVALID_HANDLE_VALUE) api.CloseHandle(r->file);
        release(r->checks); release(r->chat); release(r->compressor); release(r);
    }
    return ok?1:-1;
}


static unsigned char *utf8(const unsigned char *p,unsigned n,unsigned *size) {
    unsigned i,j=0; unsigned char *out=alloc(n*2+1); if(!out) return 0;
    for(i=0;i<n;i++) { if(p[i]<128) out[j++]=p[i]; else { out[j++]=0xc0|(p[i]>>6); out[j++]=0x80|(p[i]&63); } }
    *size=j; return out;
}
static unsigned timestamp(void) {
    SYSTEMTIME t; int year,era,yoe,doy,days; unsigned month;
    api.GetSystemTime(&t); year=t.wYear; month=t.wMonth; year-=month<=2; era=year/400; yoe=year-era*400;
    doy=(153*(month+(month>2?-3:9))+2)/5+t.wDay-1;
    days=era*146097+yoe*365+yoe/4-yoe/100+doy-719468;
    return (unsigned)days*86400+t.wHour*3600+t.wMinute*60+t.wSecond;
}
/* Replays get shared. The spawner blanks player addresses in spawn.ini after it
   reads them, so do not store them here either. Zero the digits in place, so
   203.0.113.7 becomes 000.0.000.0. Playback opens no sockets. */
static void hide_addresses(unsigned char *p) {
    while(*p) {
        unsigned char *key,*end;
        while(*p==' '||*p=='\t'||*p=='\r'||*p=='\n') p++;
        key=p; while(*p && *p!='=' && *p!='\r' && *p!='\n') p++;
        end=p; while(end>key && (end[-1]==' '||end[-1]=='\t')) end--;
        if(*p!='=') continue;
        if(equal((char *)key,end-key,"Ip")) { while(*p && *p!='\r' && *p!='\n') { if(*p>='0'&&*p<='9') *p='0'; p++; } }
        else while(*p && *p!='\r' && *p!='\n') p++;
    }
}
static int record_setup(unsigned char *spawn,unsigned spawn_size,const char *out) {
    char scenario[1024],value[64]; unsigned map_size,utf_size,start;
    unsigned char *map=0,*front=0; int ok=0;
    if(!ini(spawn,"Settings","Scenario",scenario,sizeof(scenario)) || !equal(scenario,nr_strlen(scenario),"spawnmap.ini")) return 0;
    hide_addresses(spawn);
    map=read_path(scenario,&map_size,SETUP_LIMIT); if(!map) return 0;
    digest(map,map_size,state->header+1272);
    state->file=replay_file(out,1); if(state->file==INVALID_HANDLE_VALUE) goto done;
    state->compressor=alloc(sizeof(tdefl_compressor)); if(!state->compressor) goto done;
    U32(state->header)=0x50525259; U32(state->header+4)=1; U32(state->header+8)=HEADER_SIZE;
    U32(state->header+12)=1;
    ini(spawn,"Settings","Seed",value,sizeof(value)); U32(state->header+20)=decimal(value);
    ini(spawn,"Settings","GameSpeed",value,sizeof(value));
    /* The client displays YR speed indices; RA1 stores a 60/fps divisor. */
    { unsigned speed=decimal(value); U32(state->header+1040)=speed<=1?0:speed==2?2:speed==3?3:speed==4?4:speed==5?5:6; }
    U32(state->header+1044)=timestamp();
    U32(state->header+1096)=0x4e314152; U32(state->header+1100)=3; U32(state->header+1104)=1;
    if(!engine_hash(state->header+1208) || !write_bytes(state->file,state->header,HEADER_SIZE)) goto done;
    front=utf8(spawn,spawn_size,&utf_size); if(!front) goto done;
    start=position(); if(!start_compressor()||!compressed(front,utf_size,1)) goto done;
    U32(state->header+1032)=position()-start; U32(state->header+1084)=utf_size;
    release(front); front=utf8(map,map_size,&utf_size); if(!front) goto done;
    start=position(); if(!start_compressor()||!compressed(front,utf_size,1)) goto done;
    U32(state->header+1036)=position()-start; U32(state->header+1088)=utf_size;
    U32(state->header+1108)=position(); U32(state->header+1112)=spawn_size;
    digest(spawn,spawn_size,state->header+1240);
    if(!write_bytes(state->file,spawn,spawn_size)) goto done;
    U32(state->header+1116)=position();
    if(!start_compressor()) goto done;
    start=position(); api.SetFilePointer(state->file,0,0,FILE_BEGIN);
    if(!write_bytes(state->file,state->header,HEADER_SIZE)) goto done;
    if(api.SetFilePointer(state->file,(LONG)start,0,FILE_BEGIN)==INVALID_SET_FILE_POINTER ||
       !api.FlushFileBuffers(state->file) || !journal_open(out)) goto done;
    Sha256_Init(&state->event_hash); NativeReplay_ModeValue=1; ok=1;
done:
    if(!ok && state->journal!=INVALID_HANDLE_VALUE) {
        api.CloseHandle(state->journal);
        state->journal=INVALID_HANDLE_VALUE;
        api.DeleteFileA("native-replay-recovery.journal");
    }
    release(front); release(map); return ok;
}
static int span(unsigned off,unsigned n,unsigned total) { return off<=total && n<=total-off; }
static unsigned char *inflate(const unsigned char *file,unsigned total,unsigned off,unsigned stored,unsigned raw,unsigned limit) {
    unsigned char *p; if(!raw||raw>limit||!stored||!span(off,stored,total)) return 0;
    p=alloc(raw+1); if(!p) return 0;
    if(tinfl_decompress_mem_to_mem(p,raw,file+off,stored,0)!=raw) { release(p); return 0; } return p;
}
static int native_events_valid(const unsigned char *p,unsigned n) {
    unsigned players,pos,count,i,word;
    if(n<754 || p[0]>7 || p[1]>2 || U32(p+2)<1 || U32(p+2)>60) return 0;
    players=U32(p+49); if(players>8 || (!players&&p[0])) return 0;
    pos=754+29*players; if(pos>n) return 0;
    while(pos<n) {
        if(n-pos<4) return 0;
        count=U32(p+pos); pos+=4;
        if(count>4096||count>(n-pos)/20) return 0;
        for(i=0;i<count;i++,pos+=20) {
            word=U32(p+pos+1);
            if(p[pos]>32 || ((word>>26)&31)>=20 || (word&0x80000000)) return 0;
        }
    } return pos==n;
}
#define REPLAY_REJECT(message) do { replay_rejection_reason=message; goto done; } while(0)
static int playback_setup(const char *path) {
    HANDLE f; unsigned char *file=0,*map=0,*spawn=0; unsigned n,map_raw,header_size,version; unsigned char hash[32]; int ok=0;
    unsigned *h=(unsigned *)state->header;
    replay_rejection_reason="Replay file is invalid, incomplete, or unreadable.";
    f=replay_file(path,0);
    if(f==INVALID_HANDLE_VALUE) { replay_rejection_reason="Replay file could not be opened."; return 0; }
    file=read_handle(f,&n,512u*1024*1024); api.CloseHandle(f);
    if(!file||n<HEADER_SIZE_V2) REPLAY_REJECT("Replay file is truncated, empty, or exceeds the supported size.");
    header_size=U32(file+8); version=U32(file+1100);
    if((header_size!=HEADER_SIZE_V2 && header_size!=HEADER_SIZE) || n<header_size ||
       (version==2 && header_size!=HEADER_SIZE_V2) || (version==3 && header_size!=HEADER_SIZE) ||
       (version!=2 && version!=3)) REPLAY_REJECT("Replay uses an unsupported container version or has an invalid header.");
    nr_memcpy(state->header,file,header_size);
    if(h[0]!=0x50525259 || h[1]!=1 || h[2]!=header_size || h[1096/4]!=0x4e314152 || h[1104/4]!=1 || !(h[1056/4]&1))
        REPLAY_REJECT("Replay header is invalid or the recording was never finalized.");
    if(!engine_hash(hash)) REPLAY_REJECT("The running RA1 executable could not be fingerprinted.");
    if(nr_memcmp(hash,file+1208,32)) {
        replay_engine_mismatch=1;
        REPLAY_REJECT("This replay was recorded with a different RA1 executable. Restore the matching game build.");
    }
    if(h[1032/4]>SETUP_LIMIT*2||h[1036/4]>SETUP_LIMIT*2 ||
       h[1108/4]!=header_size+h[1032/4]+h[1036/4] ||
       !h[1112/4]||h[1112/4]>SETUP_LIMIT||!span(h[1108/4],h[1112/4],n) ||
       h[1116/4]!=h[1108/4]+h[1112/4] || !span(h[1116/4],h[1120/4],n) ||
       h[1128/4]!=h[1116/4]+h[1120/4] || !span(h[1128/4],h[1132/4],n))
        REPLAY_REJECT("Replay setup or event/check payload offsets are invalid or truncated.");
    if(version==2) { if(h[1128/4]+h[1132/4]!=n) REPLAY_REJECT("Replay has trailing or truncated payload data."); }
    else if(h[1304/4]!=h[1128/4]+h[1132/4] ||
            !span(h[1304/4],h[1308/4],n) || h[1304/4]+h[1308/4]!=n ||
            ((!h[1312/4])!=( !h[1308/4]))) REPLAY_REJECT("Replay chat stream offsets are invalid or truncated.");
    digest(file+h[1108/4],h[1112/4],hash);
    if(nr_memcmp(hash,file+1240,32)) REPLAY_REJECT("Replay setup checksum does not match.");
    state->event_size=h[1124/4]; state->check_size=h[1136/4];
    state->events=inflate(file,n,h[1116/4],h[1120/4],state->event_size,EVENTS_LIMIT);
    state->checks=inflate(file,n,h[1128/4],h[1132/4],state->check_size,CHECKS_LIMIT);
    if(!state->events||!state->checks || state->check_size%12 || !native_events_valid(state->events,state->event_size))
        REPLAY_REJECT("Replay event or frame-check stream is corrupt or incomplete.");
    digest(state->events,state->event_size,hash);
    if(nr_memcmp(hash,file+1144,32)) REPLAY_REJECT("Replay event checksum does not match.");
    digest(state->checks,state->check_size,hash);
    if(nr_memcmp(hash,file+1176,32)) REPLAY_REJECT("Replay frame-check checksum does not match.");
    if(version==3 && h[1312/4]) {
        state->chat_size=h[1312/4];
        state->chat=inflate(file,n,h[1304/4],h[1308/4],state->chat_size,CHAT_LIMIT);
        if(!state->chat || !native_chat_valid(state->chat,state->chat_size))
            REPLAY_REJECT("Replay chat stream is corrupt or incomplete.");
        digest(state->chat,state->chat_size,hash);
        if(nr_memcmp(hash,file+1316,32)) REPLAY_REJECT("Replay chat checksum does not match.");
    } else if(version==3) {
        digest("",0,hash);
        if(nr_memcmp(hash,file+1316,32)) REPLAY_REJECT("Replay empty-chat checksum does not match.");
    }
    map_raw=h[1088/4]; map=inflate(file,n,header_size+h[1032/4],h[1036/4],map_raw,SETUP_LIMIT*2);
    if(!map) REPLAY_REJECT("Replay map data is missing, truncated, or corrupt.");
    /* The client already extracts the frontend metadata. Restore the byte-exact
       game setup here before its INI parser runs; never replay viewer settings. */
    spawn=alloc(h[1112/4]+1); if(!spawn) REPLAY_REJECT("Not enough memory to restore replay setup.");
    nr_memcpy(spawn,file+h[1108/4],h[1112/4]);
    read_replay_options(spawn);
    /* The map metadata is UTF-8. Reverse the lossless Latin-1 conversion. */
    { unsigned i=0,j=0; while(i<map_raw) { unsigned c=map[i++];
        if(c>=0xc2&&c<=0xc3) { if(i==map_raw||(map[i]&0xc0)!=0x80) REPLAY_REJECT("Replay map text has invalid UTF-8."); c=((c&3)<<6)|(map[i++]&63); }
        else if(c>=128) REPLAY_REJECT("Replay map text has invalid UTF-8.");
        map[j++]=(unsigned char)c; }
      { char scenario[1024];
        digest(map,j,hash);
        if(nr_memcmp(hash,file+1272,32)) REPLAY_REJECT("Replay map checksum does not match.");
        if(!ini(spawn,"Settings","Scenario",scenario,sizeof(scenario))||!equal(scenario,nr_strlen(scenario),"spawnmap.ini") ||
           !write_path(scenario,map,j) || !write_path("spawn.ini",spawn,h[1112/4]))
            REPLAY_REJECT("Replay setup could not be restored to the game directory."); }
    }
    NativeReplay_ModeValue=2; ok=1;
done:
    release(file); release(map); release(spawn); return ok;
}
#undef REPLAY_REJECT

int NativeReplay_Bootstrap(void) {
    unsigned size; unsigned char *spawn; char request[1024],value[64]; int playback=0,ok=1;
    int recovery;
    if(!initialize_api()) return 0;
    ReplayControls_CleanupStaleSnapshots();
    recovery=recover_partial_recording();
    if(recovery<0) {
        log_line("An interrupted native replay could not be recovered; its journal was preserved.");
        show_replay_message("An interrupted RA1 replay could not be recovered automatically. The recovery journal was preserved; see replay-native.log.");
    }
    spawn=read_path("spawn.ini",&size,SETUP_LIMIT); if(!spawn) return 1;
    replay_engine_mismatch=0; replay_mismatch_frame=0; replay_rejection_reason=0;
    read_replay_options(spawn);
    ini(spawn,"Settings","ReplayFile",request,sizeof(request));
    if(*request) playback=1;
    else {
        NativeReplay_ClientRequest=ini(spawn,"Settings","EnableReplayRecording",value,sizeof(value)); if(!truth(value)) goto done;
        ini(spawn,"Settings","LoadSaveGame",value,sizeof(value)); if(truth(value)) goto done;
        ini(spawn,"Settings","IsSinglePlayer",value,sizeof(value)); if(truth(value)) goto done;
        ini(spawn,"Settings","ReplayFileOut",request,sizeof(request)); if(!*request) goto done;
    }
    state=alloc(sizeof(ReplayState));
    if(!state) {
        if(playback) replay_rejection_reason="Not enough memory to initialize native replay playback.";
        ok=!playback;
        goto done;
    }
    NativeReplay_ClientRequest=1;
    state->file=INVALID_HANDLE_VALUE;
    state->journal=INVALID_HANDLE_VALUE;
    ok=playback?playback_setup(request):record_setup(spawn,size,request);
    if(ok) {
        log_line(playback?"Native replay playback prepared.":"Native replay recording prepared.");
        if(playback) ReplayControls_OnInit();
    }
    else {
        if(playback && replay_rejection_reason) log_line(replay_rejection_reason);
        log_line(playback?"Native replay rejected.":"Native replay recording could not start; match will continue.");
        if(state->file!=INVALID_HANDLE_VALUE) api.CloseHandle(state->file);
        release(state->events); release(state->checks); release(state->chat); release(state->compressor);
        state->events=state->checks=state->chat=0; state->compressor=0;
        state->closed=1; NativeReplay_ModeValue=0; ok=!playback;
    }
done:
    release(spawn);
    /* A rejected -SPAWN playback must return to the client, not Westwood's menu. */
    if(!ok && playback) {
        if(replay_engine_mismatch) show_replay_message("This replay was recorded with a different RA1 executable. Restore the matching game build to play it.");
        else show_replay_message(replay_rejection_reason?replay_rejection_reason:"This replay is incomplete, corrupt, incompatible, or unreadable. See replay-native.log for details.");
        api.ExitProcess(1);
    }
    return ok;
}

int NativeReplay_Read(void *out,unsigned n) {
    if(!state||state->closed||NativeReplay_ModeValue!=2) return 0;
    if(n>state->event_size-state->event_pos) n=state->event_size-state->event_pos;
    nr_memcpy(out,state->events+state->event_pos,n); state->event_pos+=n; return n;
}
int NativeReplay_Write(const void *p,unsigned n) {
    if(!state||state->closed||state->failed||NativeReplay_ModeValue!=1) return 0;
    if(n>EVENTS_LIMIT-state->event_size || !journal_record(1,p,n) || !compressed(p,n,0)) { state->failed=1; return 0; }
    /* Save_Recording_Values runs after all spawner settings, before scenario RNG. */
    if(!state->event_size) U32(state->header+20)=*(unsigned *)0x680654;
    Sha256_Update(&state->event_hash,p,n); state->event_size+=n; return n;
}
int NativeReplay_Seek(int offset,int origin) {
    unsigned base=origin==0?0:origin==1?state->event_pos:state->event_size;
    if(origin<0||origin>2 || (offset<0 && 0u-(unsigned)offset>base) || (offset>=0 && (unsigned)offset>state->event_size-base)) return -1;
    state->event_pos=base+offset; return state->event_pos;
}
int NativeReplay_Size(void) { return state?state->event_size:0; }
static unsigned bounded_length(const char *p,unsigned limit) {
    unsigned n=0; while(n<limit && p[n]) n++; return n;
}
static int native_chat_valid(const unsigned char *p,unsigned n) {
    unsigned pos=0,frame=0,previous=0,nick_len,text_len;
    while(pos<n) {
        if(n-pos<8) return 0;
        frame=U32(p+pos); nick_len=p[pos+5]; text_len=(unsigned)p[pos+6]|((unsigned)p[pos+7]<<8);
        if(nick_len>11 || !text_len || text_len>119 || n-pos-8<nick_len+text_len || (pos && frame<previous)) return 0;
        pos+=8+nick_len+text_len; previous=frame;
    }
    return pos==n;
}
int NativeReplay_RecordChat(const char *nickname,const char *text,unsigned color,unsigned frame) {
    unsigned nick_len,text_len,needed,cap; unsigned char *p;
    if(!state || state->closed || NativeReplay_ModeValue!=1 || state->failed) return 0;
    nick_len=bounded_length(nickname,12); text_len=bounded_length(text,120);
    if(nick_len>11 || !text_len || text_len>119) return 0;
    needed=8+nick_len+text_len;
    if(needed>CHAT_LIMIT-state->chat_size) { state->failed=1; log_line("Native replay chat buffer exhausted; recording is incomplete."); return 0; }
    if(state->chat_size+needed>state->chat_cap) {
        cap=state->chat_cap?state->chat_cap*2:4096;
        while(cap<state->chat_size+needed && cap<CHAT_LIMIT) cap*=2;
        if(cap>CHAT_LIMIT) cap=CHAT_LIMIT;
        p=state->chat?api.HeapReAlloc(heap,0,state->chat,cap):alloc(cap);
        if(!p) { state->failed=1; log_line("Native replay chat allocation failed; recording is incomplete."); return 0; }
        state->chat=p; state->chat_cap=cap;
    }
    p=state->chat+state->chat_size; U32(p)=frame; p[4]=(unsigned char)color; p[5]=(unsigned char)nick_len;
    p[6]=(unsigned char)text_len; p[7]=(unsigned char)(text_len>>8);
    nr_memcpy(p+8,nickname,nick_len); nr_memcpy(p+8+nick_len,text,text_len);
    if(!journal_record(3,p,needed)) { state->failed=1; return 0; }
    state->chat_size+=needed; return 1;
}
void NativeReplay_ChatFrame(unsigned frame) {
    int seeking;
    if(!state || state->closed || NativeReplay_ModeValue!=2) return;
    if(state->chat_frame_valid && frame<state->chat_last_frame) state->chat_pos=0;
    state->chat_frame_valid=1;
    state->chat_last_frame=frame;
    seeking=pb_seeking;
    while(state->chat_pos<state->chat_size) {
        unsigned char *p=state->chat+state->chat_pos; unsigned nick_len=p[5];
        unsigned text_len=(unsigned)p[6]|((unsigned)p[7]<<8); char nickname[12],text[120];
        if(U32(p)>frame) break;
        if(!seeking) {
            nr_memcpy(nickname,p+8,nick_len); nickname[nick_len]=0;
            nr_memcpy(text,p+8+nick_len,text_len); text[text_len]=0;
            Replay_Chat_Display(nickname,text,p[4]);
        }
        state->chat_pos+=8+nick_len+text_len;
    }
}
int NativeReplay_Frame(unsigned frame,unsigned seed,unsigned crc) {
    unsigned sample[3]; sample[0]=frame; sample[1]=seed; sample[2]=crc;
    if(!state||state->closed) return 1;
    if(NativeReplay_ModeValue==1) {
        if(state->failed) return 1;
        if(state->check_size+12>state->check_cap) {
            unsigned cap=state->check_cap?state->check_cap*2:65536; void *p;
            if(cap>CHECKS_LIMIT) cap=CHECKS_LIMIT;
            p=cap>=state->check_size+12?(state->checks?api.HeapReAlloc(heap,0,state->checks,cap):alloc(cap)):0;
            if(!p) { state->failed=1; log_line("Native replay check buffer exhausted; recording is incomplete."); return 1; }
            state->checks=p; state->check_cap=cap;
        }
        nr_memcpy(state->checks+state->check_size,sample,12); state->check_size+=12; state->last_frame=frame;
        if(!journal_record(2,sample,12) ||
           (state->event_size &&
            (!state->journal_checkpointed || frame-state->journal_checkpoint_frame>=300u) &&
            !journal_checkpoint(frame))) {
            state->failed=1;
            log_line("Native replay recovery journal write failed.");
            return 1;
        }
    } else if(NativeReplay_ModeValue==2) {
        if(state->check_pos==state->check_size) return 0;
        if(nr_memcmp(sample,state->checks+state->check_pos,12)) {
            const unsigned char *expected=state->checks+state->check_pos;
            state->failed=1;
            replay_mismatch_frame=frame;
            number_line("Native replay state mismatch at frame ",frame);
            number_line("Expected frame: ",U32(expected));
            number_line("Expected RNG seed: ",U32(expected+4));
            number_line("Actual RNG seed: ",seed);
            number_line("Expected CRC: ",U32(expected+8));
            number_line("Actual CRC: ",crc);
            return 0;
        }
        state->check_pos+=12; state->last_frame=frame;
    }
    return 1;
}
int NativeReplay_Close(void) {
    unsigned start; int ok;
    if(!state||state->closed) return 0;
    state->closed=1;
    if(NativeReplay_ModeValue==1) {
        ok=!state->failed&&state->event_size&&state->check_size&&compressed(0,0,1);
        U32(state->header+1120)=position()-U32(state->header+1116);
        U32(state->header+1124)=state->event_size; Sha256_Final(&state->event_hash,state->header+1144);
        start=position(); U32(state->header+1128)=start;
        if(ok) ok=start_compressor()&&compressed(state->checks,state->check_size,1);
        U32(state->header+1132)=position()-start; U32(state->header+1136)=state->check_size;
        digest(state->checks,state->check_size,state->header+1176);
        U32(state->header+1052)=state->last_frame;
        U32(state->header+1304)=position(); U32(state->header+1308)=0; U32(state->header+1312)=state->chat_size;
        if(ok && state->chat_size) {
            start=position();
            if(!start_compressor() || !compressed(state->chat,state->chat_size,1)) ok=0;
            U32(state->header+1308)=position()-start;
        }
        digest(state->chat?state->chat:(const unsigned char *)"",state->chat_size,state->header+1316);
        U32(state->header+1056)=0;
        if(api.SetFilePointer(state->file,0,0,FILE_BEGIN)==INVALID_SET_FILE_POINTER ||
           !write_bytes(state->file,state->header,HEADER_SIZE) ||
           !api.FlushFileBuffers(state->file)) ok=0;
        if(ok) {
            unsigned complete=1;
            if(api.SetFilePointer(state->file,1056,0,FILE_BEGIN)==INVALID_SET_FILE_POINTER ||
               !write_bytes(state->file,&complete,4) ||
               !api.FlushFileBuffers(state->file)) ok=0;
        }
        api.CloseHandle(state->file);
        log_line(ok?"Native replay recording finalized.":"Native replay recording incomplete.");
        number_line("Recorded frame/RNG/CRC samples: ",state->check_size/12);
    } else {
        ok=!state->failed && state->check_pos==state->check_size;
        log_line(ok?"Native replay playback: all frame/RNG/CRC samples match.":"Native replay playback ended before all samples matched.");
        number_line("Matched frame/RNG/CRC samples: ",state->check_pos/12);
        if(state->failed) show_replay_message("Replay playback stopped because the game state diverged from the recording. The first mismatch frame and expected/actual RNG and CRC values are in replay-native.log.");
    }
    if(NativeReplay_ModeValue==1 && state->journal!=INVALID_HANDLE_VALUE) {
        api.FlushFileBuffers(state->journal);
        api.CloseHandle(state->journal);
        state->journal=INVALID_HANDLE_VALUE;
        if(ok) api.DeleteFileA("native-replay-recovery.journal");
    }
    if(NativeReplay_ModeValue==2) ReplayControls_OnClose();
    release(state->events); release(state->checks); release(state->chat); release(state->compressor);
    state->events=state->checks=state->chat=0; state->compressor=0; NativeReplay_Bound=0; return 0;
}

unsigned NativeReplay_GetTotalFrames(void) {
    if(!state || NativeReplay_ModeValue!=2) return 0;
    if(state->check_size >= 12) return (state->check_size / 12u) - 1u;
    return U32(state->header + 1052);
}

/* Nominal match rate. The header keeps GameSpeed as 60 Hz ticks per frame; 0 is
   "as fast as possible" and counts as 60 FPS. DesiredFrameRate is not usable here:
   it stays 0 in skirmish and changes during a network match. */
unsigned NativeReplay_GetFps(void) {
    unsigned ticks;
    if(!state) return 60u;
    ticks = U32(state->header + 1040);
    if(ticks < 1) ticks = 1;
    if(ticks > 6) ticks = 6;
    return 60u / ticks;
}

void NativeReplay_GetCursors(unsigned *event_pos, unsigned *check_pos, unsigned *last_frame) {
    if(!state) { *event_pos=0; *check_pos=0; *last_frame=0; return; }
    *event_pos = state->event_pos;
    *check_pos = state->check_pos;
    *last_frame = state->last_frame;
}

void NativeReplay_SetCursors(unsigned event_pos, unsigned check_pos, unsigned last_frame) {
    if(!state) return;
    if(event_pos <= state->event_size) state->event_pos = event_pos;
    if(check_pos <= state->check_size) state->check_pos = check_pos;
    state->last_frame = last_frame;
    state->failed = 0;
}

int NativeReplay_IsAtEnd(void) {
    if(!state || state->closed || NativeReplay_ModeValue!=2) return 0;
    return state->check_size > 0 && state->check_pos >= state->check_size;
}
