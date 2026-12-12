import os
import subprocess
import pickle
import yaml

def handler(request):
    name = request.args['name']
    os.system('ping ' + name)
    subprocess.run('ls ' + name, shell=True)
    eval(name)
    pickle.loads(request.data)
    yaml.load(request.data)
    return name
