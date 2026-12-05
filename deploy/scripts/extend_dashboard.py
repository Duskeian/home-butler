from pathlib import Path
p=Path('/mnt/nvme_data/www/ipad4-dashboard/index.html')
s=p.read_text()
style="""    .household-strip {padding:9px 12px;margin-bottom:9px;border-radius:9px;background:#1d2b43;color:#e5eefb}
    .household-strip span {display:inline-block;margin:0 14px 4px 0;font-size:13px}
    .household-strip .household-updated {color:#a5b9d3;font-size:11px}
"""
section="""    <div class="household-strip" aria-label="智能管家状态">
      <span id="homeGas">燃气 · 读取中</span><span id="homeWeather">温湿度 · 读取中</span>
      <span id="homeSiteA">主宅 · 读取中</span><span id="homeSiteB">副宅 · 读取中</span>
      <span id="homeInbox">Inbox · 读取中</span><span class="household-updated" id="homeUpdated"></span>
    </div>
"""
js="""  <script>
    (function () {
      function set(id, message) { document.getElementById(id).textContent = message; }
      function reportDate(seconds) {
        var d = new Date(seconds * 1000);
        function two(n) { return n < 10 ? "0" + n : n; }
        return two(d.getMonth()+1) + "-" + two(d.getDate()) + " " + two(d.getHours())+":"+two(d.getMinutes());
      }
      function anomaly(site, value) {
        return site + " · " + (value ? value.reason + " " + reportDate(value.at) : "无异常记录");
      }
      function env(data) {
        return data && data.temp != null && data.humi != null ? data.temp + " °C / " + data.humi + "%" : "暂无";
      }
      function refresh() {
        httpGetJson("/household.json?t=" + new Date().getTime(), function (err, data) {
          if (err || !data) { set("homeUpdated", "状态暂不可达"); return; }
          var gas = data.gas || {}, anomalies = data.anomalies, probe = data.probe || {};
          var gasLine = gas.days != null ? "预计 " + gas.days + " 天（" + gas.basis + "）" : "待补足读数";
          if (gas.reading) gasLine += " · 实测 " + gas.reading;
          if (gas.checked && new Date().getTime()/1000 - gas.checked > 35 * 60) gasLine += " · 估算已过期";
          set("homeGas", "燃气 · " + gasLine);
          set("homeWeather", "室内 " + env(data.indoor) + " · 示例城市室外 " + env(data.outdoor));
          set("homeSiteA", anomalies ? anomaly("主宅", anomalies["主宅"]) : "主宅 · 暂无数据");
          set("homeSiteB", (anomalies ? anomaly("副宅", anomalies["副宅"]) : "副宅 · 暂无数据")
            + (probe.ok === false ? " · 探活异常" : ""));
          set("homeInbox", "Inbox · " + (data.inbox == null ? "暂无" : data.inbox + " 项未归档"));
          set("homeUpdated", (new Date().getTime()/1000 - data.at > 12 * 60 ? "数据已过期 · " : "更新 · ") + reportDate(data.at));
        });
      }
      refresh();
      setInterval(refresh, 60000);
    })();
  </script>
"""
assert s.count('<div class="container">')==1 and s.count("</body>")==1
s=s.replace("</style>",style+"</style>",1)
s=s.replace('  <div class="container">\n','  <div class="container">\n'+section,1)
s=s.replace("</body>",js+"</body>",1)
p.with_name(".household-index.pending").write_text(s)
