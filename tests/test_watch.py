import ast
from types import SimpleNamespace

class States(dict):
    def __call__(self, key):
        return self.get(key, '')
    def __getitem__(self, key):
        if key not in self:
            return None
        return SimpleNamespace(state=self.get(key), last_reported=self.get(key+'.report',1800000000),
                               last_changed=self.get(key+'.change',1800000000))

import json
from pathlib import Path
import unittest
import yaml
from jinja2.nativetypes import NativeEnvironment
from jinja2 import StrictUndefined

CONFIG = yaml.safe_load((Path(__file__).parents[1]/'examples/packages/floor_heat_watch.yaml').read_text())
AUTOS = CONFIG['automation']

class Watch(unittest.TestCase):
    def setUp(self):
        self.states = States()
        self.env = NativeEnvironment(undefined=StrictUndefined,trim_blocks=True,lstrip_blocks=True)
        self.env.filters.update(to_json=json.dumps, from_json=lambda s,d:json.loads(s) if s else d)
        self.env.globals.update(states=self.states,
            is_state=lambda k,v:self.states.get(k)==v, is_state_attr=lambda *args:True,
            config_entry_id=lambda x:'test', config_entry_attr=lambda e,k:dict(domain='xiaomi_home',state='loaded')[k],
            is_number=lambda x:x.isnumeric(), as_timestamp=lambda t:t, now=lambda:self.clock)
        self.states['input_boolean.floor_heat_automation_enabled']='on'
        self.rooms=AUTOS[0]['actions'][0]['variables']['rooms']
        for r in self.rooms:
            self.states[r['temp']]='20'
            self.states[r['valve']]='off'
            self.states['input_boolean.floor_heat_'+r['key']+'_enabled']='on'
            self.states['input_number.floor_heat_'+r['key']+'_target_temp']='21.5'
        self.states[AUTOS[0]['actions'][0]['variables']['pump']]='on'

    def tick(self,idx,seconds):
        self.clock=1800000000+seconds
        v={}
        for step in AUTOS[idx]['actions']:
            for name,value in step.get('variables',{}).items():
                v[name]=self.env.from_string(value).render(v) if isinstance(value,str) else value
                if isinstance(v[name],str) and v[name].strip().startswith(("[","{")):
                    v[name]=ast.literal_eval(v[name].strip())
        record=v['record'] if idx==0 else v['result']['times']
        stored='v'+json.dumps(record)
        self.assertLessEqual(len(stored),255)
        self.states[v['store_id']]=stored
        return v

    def test_freeze(self):
        r=self.rooms[2]
        self.assertFalse(self.tick(0,14399)['missing'])
        self.assertEqual(len(self.tick(0,14400)['missing']),8)
        for room in self.rooms:
            self.states[room['temp']+'.report']=1800043200
        prefix=r['temp'].split('_temperature_p_')[0]
        self.states[prefix+'_relative_humidity_p_2_2']='37'
        self.states[prefix+'_atmospheric_pressure_p_2_3']='1037'
        self.assertEqual(self.tick(0,43200)['missing'],['老人房温湿度及气压12小时未变化'])
        self.states[prefix+'_relative_humidity_p_2_2.change']=1800043200
        self.assertFalse(self.tick(0,43201)['missing'])

    def test_cold(self):
        self.assertFalse(self.tick(1,0)['result']['alerts'])
        self.assertFalse(self.tick(1,1799)['result']['alerts'])
        self.assertEqual(len(self.tick(1,1800)['result']['alerts']),8)
        self.assertFalse(self.tick(1,1860)['result']['alerts'])
        self.states[self.rooms[0]['valve']]='on'
        self.states[AUTOS[1]['actions'][0]['variables']['boiler']]='heat'
        self.states[self.rooms[1]['temp']]='unavailable'
        self.states['input_boolean.floor_heat_lao_ren_fang_enabled']='off'
        self.assertEqual(len(self.tick(1,1920)['result']['cold']),5)

    def test_recovery(self):
        valve=self.rooms[0]['valve']
        self.states[valve]='unavailable'
        for t in (0,180,299,300,599,600,660,1799,1800,3600):
            v=self.tick(0,t)
            self.assertEqual(v['retry'],t in (300,1800))
            self.assertEqual(v['alert'],t==600)
        self.states[valve]='off'
        self.assertFalse(self.tick(0,3700)['restored'])
        self.assertTrue(self.tick(0,3880)['restored'])
        self.assertFalse(self.tick(0,3940)['restored'])



class UpgradeAutomation(unittest.TestCase):
    def test_failure_and_recovery(self):
        guard = next(x for x in AUTOS if x["id"] == "xiaomi_home_upgrade_guard")
        env = NativeEnvironment(undefined=StrictUndefined)
        actions = guard["actions"]
        for response, expected in [
            (dict(ok=True, entities=17, version="v0.5.0", count=112, committed=False), True),
            (dict(ok=True, entities=16, version="v0.5.0", count=112, committed=False), False),
            (dict(ok=False, reason="需要重启"), False),
            (None, False),
        ]:
            values = {"review": response}
            for action in actions:
                for name, template in action.get("variables", {}).items():
                    if name in ("reason", "passed", "summary"):
                        values[name] = env.from_string(template).render(values)
            self.assertEqual(values["passed"], expected)
            self.assertTrue(values["summary"].startswith("ok " if expected else "blocked "))

    def test_blocked_fallback(self):
        env = NativeEnvironment(undefined=StrictUndefined)
        branch = AUTOS[0]["actions"][-1]["then"][0]
        self.assertEqual(branch["else"][0]["action"], "homeassistant.reload_config_entry")
        for status, expected in [("blocked failure",False), ("pending",False), ("ok v1 17 112",True)]:
            result = env.from_string(branch["if"]).render(states=lambda _:status, tries=1, detail="未上报")
            self.assertEqual(result,expected)


if __name__ == "__main__":
    unittest.main()
