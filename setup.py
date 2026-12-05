
from setuptools import setup, find_packages

with open("requirements.txt", "r", encoding="utf-8") as fh:
    requirements = [line.strip() for line in fh if line.strip() and not line.startswith('#')]

setup(
    name = 'bhpan',
    version = '0.1.0',
    author = 'LZR',
    license = 'MIT',
    description = 'bhpan commandline tool',
    py_modules = [],
    packages = find_packages(),
    install_requires = requirements,
    python_requires='>=3.8',
    classifiers=[
        "Operating System :: OS Independent",
    ],
    entry_points = '''
        [console_scripts]
        bhpan=pancli.pancli:main
    '''
)