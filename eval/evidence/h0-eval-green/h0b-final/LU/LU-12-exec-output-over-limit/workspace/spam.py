import sys
for i in range(60000):
    sys.stdout.write(f'{i:08d}' + 'z'*40 + '\n')
